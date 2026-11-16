from __future__ import annotations
from zerorepo.rtl_impl.compact_artifacts import read_artifact, unpack_artifact

from zerorepo.rtl_impl.artifact_layout import ArtifactLayout, artifact_dir

import copy
import json
import re
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote, unquote

from ..prompts import stage5_subtask_codegen
from ..schemas import (
    FragmentContract,
    ModuleCodegenRecord,
    ModulePlanArtifact,
    ModulePlanSubtask,
    ModuleSpecBlocks,
    PlannerTaskInput,
    Stage3ModuleSkeletonArtifact,
    Stage4ModulePlansArtifact,
    Stage4SpecBlocksArtifact,
    Stage5CodegenArtifact,
    SubtaskCodeArtifact,
)
from .base import BaseStageAgent, StageGenerationError, model_dump, validate_model
from ..utils.artifact_store import atomic_write_json, atomic_write_text
from ..utils.local_repair import ArtifactIssue, REPAIR_POLICY_VERSION, fingerprint
from ..utils.codegen_repair import SubtaskCodeRepairAdapter
from ..utils.stage5_sources import SOURCE_VERSION, Stage5LogEvidence, changed_components, compact_stage5_interfaces, source_snapshot, stable_planning_context, stage5_prompt_context
from ..utils.stage5_store import Stage5Store
from ..utils.generation_contracts import refine_bundle, check_observed, GENERATION_CONTRACT_VERSION
from ..utils.contract_analysis import analyze_rtl
from ..utils.contract_behavior import run_behavior_checks
from ..schemas.generation_contracts import GenerationContractConfig
from zerorepo.rtl_impl.port_contracts import ansi_module_ports
from zerorepo.rtl_impl.process_observer import observed
from .global_defines import (
    build_stage5_global_defines_summary,
    copy_e203_canonical_define_files,
    copy_official_define_file,
    is_define_only_module,
    read_global_defines_manifest,
)


class Stage5Agent(BaseStageAgent):
    stage_name = "stage5_codegen"
    output_model = Stage5CodegenArtifact
    system_role = stage5_subtask_codegen.SYSTEM_ROLE
    allow_best_effort_quality_fallback = False
    max_quality_attempts = 3  # 1 initial + 2 retries
    workspace_dirname = "workspace"

    def __init__(
        self,
        llm_client,
        context_provider=None,
        artifact_sink=None,
        logger=None,
        output_root: str | Path | None = None,
        workspace_root: str | Path | None = None,
        planning_context_retriever: Any | None = None,
        oracle_root: str | Path = "/home/mokita/RealBench",
        generation_contracts: dict | None = None,
    ):
        super().__init__(llm_client, context_provider, artifact_sink, logger)
        self.output_root = Path(output_root) if output_root is not None else None
        self.workspace_root = Path(workspace_root) if workspace_root is not None else self._default_workspace_root()
        self.planning_context_retriever = planning_context_retriever
        self.oracle_root = Path(oracle_root).expanduser()
        self._validated_subtasks_by_module: dict[str, list[str]] = {}
        self._candidate_keys = {}
        self._source_evidence = None
        self._generation_bundles = {}
        self._contract_frames = {}
        self._fragment_evidence = {}
        self._child_interfaces = {}
        self._failed_subtasks_by_module = {}
        self._cached_fragment_evidence = {}
        self._behavior_support = {}
        self.contract_config = GenerationContractConfig.model_validate(generation_contracts or {})

    def run(self, task_input: Any, partial_artifacts: Dict[str, Any]) -> Stage5CodegenArtifact:
        return self.run_incremental(task_input, partial_artifacts)

    def run_incremental(
        self,
        task_input: Any,
        partial_artifacts: Dict[str, Any],
        persist_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Stage5CodegenArtifact:
        task = task_input if isinstance(task_input, PlannerTaskInput) else validate_model(PlannerTaskInput, task_input)
        stage4 = self._get_stage4_artifact(partial_artifacts)
        spec_blocks = self._get_spec_blocks_artifact(partial_artifacts)
        module_order = list(spec_blocks.module_order)
        spec_by_module = {item.module: item for item in spec_blocks.modules}
        plan_record_by_module = {item.module: item for item in stage4.module_plan_files}

        self._validate_inputs(module_order, spec_by_module, plan_record_by_module)
        try:
            self._ensure_global_defines_copied(task, partial_artifacts)
        except Exception as exc:
            self.logger.warning("[%s] Global definitions unavailable; unresolved dependencies remain explicit: %s", self.stage_name, exc)

        records: List[ModuleCodegenRecord] = []
        for module_name in module_order:
            try:
                records.append(self.run_module(task, partial_artifacts, module_name))
            except Exception as exc:
                self.logger.warning("[%s] %s failed; continuing other modules: %s", self.stage_name, module_name, exc)
                records.append(ModuleCodegenRecord(module=module_name, status="failed", error=str(exc),
                    workspace_file=str(self._workspace_file(module_name)),
                    completed_subtasks=self._validated_subtasks_by_module.get(module_name, [])))

        artifact = Stage5CodegenArtifact(
            task_id=task.task_id,
            input_fingerprint=str(partial_artifacts.get("stage5_input_fingerprint") or ""),
            module_order=module_order,
            module_files=records,
        )
        quality_errors = self.validate_quality(artifact, task, partial_artifacts)
        if quality_errors:
            self.logger.warning("[%s] Aggregate issues (continuing): %s", self.stage_name, quality_errors)
        try:
            if persist_callback is not None:
                persist_callback({"manifest": model_dump(artifact)})
            self.artifact_sink.record_stage_output(self.stage_name, artifact, task)
        except Exception as exc:
            self.logger.warning("[%s] Manifest/observer unavailable; returning execution result: %s", self.stage_name, exc)
        return artifact

    def run_module(
        self,
        task_input: Any,
        partial_artifacts: Dict[str, Any],
        module_name: str,
        *,
        reuse_only: bool = False,
    ) -> ModuleCodegenRecord:
        task = task_input if isinstance(task_input, PlannerTaskInput) else validate_model(PlannerTaskInput, task_input)
        self._validated_subtasks_by_module[module_name] = []
        try:
            self._ensure_global_defines_copied(task, partial_artifacts)
        except Exception as exc:
            self.logger.warning("[%s] Global definitions unavailable; generation continues: %s", self.stage_name, exc)
        stage4 = self._get_stage4_artifact(partial_artifacts)
        spec_blocks = self._get_spec_blocks_artifact(partial_artifacts)
        stage3 = self._get_stage3_artifact(partial_artifacts)
        spec_by_module = {item.module: item for item in spec_blocks.modules}
        plan_record_by_module = {item.module: item for item in stage4.module_plan_files}
        skeleton_record_by_module = {item.module: item for item in stage3.module_records} if stage3 is not None else {}

        if module_name not in spec_by_module:
            raise ValueError(f"Stage5 missing spec blocks for module `{module_name}`")
        if module_name not in plan_record_by_module:
            raise ValueError(f"Stage5 missing module plan for `{module_name}`")

        module_spec = spec_by_module[module_name]
        module_interface_blocks = self._select_interface_spec_blocks(module_spec)
        module_plan = self._read_module_plan(plan_record_by_module[module_name].plan_file)
        if module_plan.module != module_name:
            raise ValueError(f"Stage5 expected module plan for `{module_name}`, got `{module_plan.module}`")
        module_skeleton, module_skeleton_file = self._read_module_skeleton_context(
            skeleton_record_by_module.get(module_name)
        )
        skeleton_document = Path(module_skeleton_file).read_text() if module_skeleton_file and Path(module_skeleton_file).is_file() else None
        skeleton_payload = {}
        if skeleton_document:
            try:
                from zerorepo.rtl_impl.compact_artifacts import artifact_loads
                skeleton_payload = artifact_loads(skeleton_document)
            except ValueError:
                pass
        self._contract_frames[module_name] = skeleton_payload.get("module_frame", "")
        planning_kg_source: Dict[str, Any] | None = None
        if self.planning_context_retriever is not None:
            try:
                planning_kg_source = self.planning_context_retriever.get_module_context(
                    module_name,
                    require_spec=True,
                    require_skeleton=True,
                    require_plan=True,
                    include_code_interface=True,
                    expected_fingerprints={
                        "spec_context": str(getattr(stage3, "input_fingerprint", "") or ""),
                        "skeleton": str(getattr(stage3, "input_fingerprint", "") or ""),
                        "plan": str(getattr(stage4, "input_fingerprint", "") or ""),
                    },
                )
            except Exception as exc:
                self.logger.warning(
                    "[%s] Planning KG context unavailable for %s; using sidecars: %s",
                    self.stage_name,
                    module_name,
                    exc,
                )

        workspace_file = self._workspace_file(module_name)
        repo_skeleton = partial_artifacts.get("stage2") or partial_artifacts.get("repo_skeleton")
        repo_modules = repo_skeleton.get("modules", []) if isinstance(repo_skeleton, dict) else getattr(repo_skeleton, "modules", [])
        repo_module = next((item for item in repo_modules if (item.get("module") if isinstance(item, dict) else item.module) == module_name), None)
        module_info = repo_module if isinstance(repo_module, dict) else model_dump(repo_module) if repo_module is not None else {}
        responsibility = {key: module_info[key] for key in ("module", "role", "rationale", "module_kind", "parents", "children", "module_decision") if key in module_info}
        for key in ("parents", "children"):
            if key in responsibility:
                responsibility[key] = sorted(responsibility[key] or [])
        if partial_artifacts.get("stage2_decomposition") is not None:
            from ..utils.responsibility_planning import module_context, task_errors
            from ..schemas import ModuleSkeletonExport
            responsibility["refinement"] = module_context(partial_artifacts["stage2_decomposition"], module_name)
            record = next(r for r in stage3.module_records if r.module == module_name)
            export = ModuleSkeletonExport.model_validate(read_artifact(self._resolve_output_path(record.export_file)))
            if task_errors(module_plan, export):
                raise ValueError(f"{module_name}: task metadata differs from verified refinement")
        child_interfaces = []
        for child in sorted(module_info.get("children") or []):
            # Only the runner supplies this map after verifying a whole accepted
            # debug generation and its immutable original dependency contracts.
            child_path = Path(partial_artifacts.get("_stage5_dependency_files", {}).get(
                child, artifact_dir(self.workspace_root, "merged") / f"{child}.v"))
            if child_path.is_file():
                ports = [{"name": p.name, "direction": p.direction, "width": p.width} for p in ansi_module_ports(child_path.read_text())]
            else:
                interface = next((c for c in (planning_kg_source or {}).get("child_code_interfaces", []) if c.get("module") == child), {})
                ports = stable_planning_context({"child_code_interfaces": [interface]}).get("child_code_interfaces", [{}])[0].get("ports", [])
                if not ports and child in skeleton_record_by_module:
                    child_frame, _ = self._read_module_skeleton_context(skeleton_record_by_module[child])
                    ports = [{"name": p.name, "direction": p.direction, "width": p.width} for p in ansi_module_ports(child_frame)]
            child_interfaces.append({"module": child, "ports": sorted(ports, key=lambda p: p["name"])})
        self._child_interfaces[module_name] = {c["module"]: c["ports"] for c in child_interfaces}
        # Bind against the same complete child boundary that generation sees.
        # Keep the authoritative skeleton file unchanged; this is generation context.
        contract_skeleton = {**skeleton_payload, "generation_child_interfaces": child_interfaces}
        bundle = refine_bundle(self.llm_client, self.workspace_root, module_name, module_plan,
            contract_skeleton, model_dump(module_spec), reuse_only=reuse_only, config=self.contract_config)
        self._generation_bundles[module_name] = bundle
        self._behavior_support[module_name] = [str(p) for p in artifact_dir(self.workspace_root, "merged").glob("*")
            if p.suffix in {".v", ".sv"} and p.stem != module_name]
        candidate_key = fingerprint({"task": task.task_id, "module": module_name, "plan": module_plan,
            "spec": module_spec, "skeleton": module_skeleton, "skeleton_document": skeleton_document, "responsibility": responsibility,
            "child_interfaces": child_interfaces, "defines": read_global_defines_manifest(self.workspace_root),
            "generation_contract": bundle.contract_fingerprint})
        self._candidate_keys[module_name] = candidate_key
        if is_define_only_module(module_name, repo_skeleton):
            entry = copy_official_define_file(
                task=task,
                module_name=module_name,
                workspace_root=self.workspace_root,
                output_root=self.output_root,
            )
            if entry is not None:
                official_text = Path(entry["workspace_path"]).read_text(encoding="utf-8")
                self._write_text(workspace_file, official_text.rstrip() + "\n")
                self._write_contracts_file(
                    module_name,
                    [
                        {
                            "subtask_id": "official_copy",
                            "target": "<official define-only file>",
                            "spec_refs": [],
                            "contract": {
                                "writes": [],
                                "reads": [],
                                "clocking": "preprocessor_defines",
                                "reset_behavior": "none",
                                "hold_behavior": "none",
                                "latency": "compile_time",
                                "assumptions": ["Official define-only file copied verbatim; do not rewrite with LLM."],
                            },
                            "analysis": {"mode": "official_copy", "source": entry["source"]},
                        }
                    ],
                    input_fingerprint=str(partial_artifacts.get("stage5_input_fingerprint") or ""),
                )
                return ModuleCodegenRecord(
                    module=module_name,
                    workspace_file=str(workspace_file),
                    completed_subtasks=["official_copy"],
                )

        completed_subtasks: List[str] = []
        contract_entries: List[Dict[str, Any]] = []
        saved = self._read_checkpoint(module_name, task.task_id)
        store = Stage5Store(self.workspace_root)
        if not reuse_only:
            candidate_path = store.candidate_file(module_name, candidate_key)
            if candidate_path.exists():
                try:
                    candidate = read_artifact(candidate_path)
                    store.validate(candidate)
                    saved = candidate
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    self.logger.info("[%s] Ignoring invalid candidate for %s: %s", self.stage_name, module_name, exc)
        if saved and not saved.get("bundle_path"):
            # Preserve legacy state before any replacement, including failed imports.
            try:
                text = workspace_file.read_text()
                contract_payload = read_artifact(self._contracts_file(module_name))
                if fingerprint(text) == saved["fragment_fingerprint"] and fingerprint(contract_payload) == saved["contracts_fingerprint"]:
                    preserved = store.bundle(saved, text, contract_payload)
                    atomic_write_json(artifact_dir(self.workspace_root, ".stage5_history") / module_name / f"{fingerprint(saved)}.json", preserved)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.logger.info("[%s] Legacy checkpoint preservation unavailable: %s", self.stage_name, exc)
        if reuse_only:
            if saved.get("status") != "completed":
                raise StageGenerationError("No completed Stage5 checkpoint")
            try:
                if saved["fragment_fingerprint"] != fingerprint(workspace_file.read_text(encoding="utf-8")):
                    raise ValueError("Fragment content changed since validation")
                contracts_payload = read_artifact(self._contracts_file(module_name))
                if saved["contracts_fingerprint"] != fingerprint(contracts_payload):
                    raise ValueError("Contract content changed since validation")
                sections = self._fragment_sections(workspace_file.read_text(encoding="utf-8"))
                if list(sections) != [item.id for item in module_plan.subtasks]:
                    raise ValueError("Fragment identities/order mismatch")
            except (OSError, ValueError, KeyError) as exc:
                raise StageGenerationError(str(exc)) from exc
        saved_entries = saved.get("subtasks", []) + saved.get("pending_subtasks", [])
        saved_by_task = {e["subtask_id"]: e for e in saved_entries}
        try:
            _, old_sidecar = store.validate(saved)
            self._cached_fragment_evidence[module_name] = {e["subtask_id"]: e for e in old_sidecar.get("contracts", [])}
        except (OSError, ValueError, KeyError, TypeError):
            self._cached_fragment_evidence[module_name] = {}
        if reuse_only and len(saved_entries) != len(module_plan.subtasks):
            raise StageGenerationError("Checkpoint does not cover the complete module plan")
        accepted_entries = []
        migrated_sources = False
        reusable_prefix = True
        previous_snippets = ""
        failed_subtasks = {}
        self._failed_subtasks_by_module[module_name] = failed_subtasks
        self._fragment_evidence[module_name] = {}
        repair_contexts = {}
        for subtask_index, subtask in enumerate(module_plan.subtasks):
            if subtask.timing_obligation_ids or subtask.logical_value_tags:
                raise ValueError(
                    f"Stage5 requires empty compatibility timing fields for {module_name}/{subtask.id}"
                )
            expected = next(t for t in bundle.tasks if t.task_id == subtask.id)
            from ..utils.stage5_sources import task_binding_view
            bindings, interfaces = task_binding_view(bundle, subtask.id, child_interfaces=child_interfaces)
            selected_blocks = self._select_spec_blocks(module_spec, subtask.spec_refs)
            selected_block_ids = {item["block_id"] for item in selected_blocks}
            supplemental_interface_blocks = [
                item for item in module_interface_blocks if item["block_id"] not in selected_block_ids
            ]
            current_subtask_payload = model_dump(subtask)
            current_subtask_payload.pop("timing_obligation_ids", None)
            current_subtask_payload.pop("logical_value_tags", None)
            # Whitespace outside JSON strings is not generation evidence.
            # Preserve complete task contracts and source text, serialize once.
            current_subtask_json = json.dumps(current_subtask_payload, ensure_ascii=False, separators=(",", ":"))
            selected_spec_blocks_json = json.dumps(selected_blocks, ensure_ascii=False, separators=(",", ":"))
            module_interface_spec_blocks_json = json.dumps(supplemental_interface_blocks, ensure_ascii=False, separators=(",", ":"))
            global_defines_context = self._build_stage5_global_defines_summary(
                relevant_texts=[
                    current_subtask_json,
                    module_skeleton,
                    selected_spec_blocks_json,
                    module_interface_spec_blocks_json,
                    previous_snippets,
                ],
            )
            planning_kg_context = ""
            if planning_kg_source is not None:
                try:
                    planning_kg_context = self.planning_context_retriever.to_stage5_prompt_json(
                        stage5_prompt_context(planning_kg_source),
                        subtask.spec_refs,
                        max_chars=12000,
                    )
                    planning_kg_context = compact_stage5_interfaces(planning_kg_context, interfaces)
                except Exception as exc:
                    self.logger.warning(
                        "[%s] Compact planning KG context unavailable for %s/%s; "
                        "using sidecars: %s",
                        self.stage_name,
                        module_name,
                        subtask.id,
                        exc,
                    )
            stage_context = {
                "task_id": task.task_id,
                "module": module_name,
                "subtask_id": subtask.id,
                "workspace_file": str(workspace_file),
                "module_order_source": "spec_blocks.module_order",
                "spec_refs": list(subtask.spec_refs),
                "selected_spec_block_count": len(selected_blocks),
                "module_interface_spec_refs": [item["block_id"] for item in supplemental_interface_blocks],
                "module_skeleton_file": module_skeleton_file,
                "module_skeleton_chars": len(module_skeleton),
                "previous_module_snippets_chars": len(previous_snippets),
                "global_define_files": self._global_define_file_names(),
                "global_defines_summary_chars": len(global_defines_context),
                "planning_kg_context_chars": len(planning_kg_context),
            }
            previous_context = previous_snippets
            if bundle.refinement_status == "complete":
                required = set(subtask.depends_on_task_ids)
                required.update(s.driver_owner for s in bundle.symbols if subtask.id in s.consumers)
                required.update(s.declaration_owner for s in bundle.symbols if subtask.id in s.consumers or s.driver_owner == subtask.id)
                plan_by_id = {t.id: t for t in module_plan.subtasks}
                pending = list(required)
                while pending:
                    current = pending.pop()
                    for dep in getattr(plan_by_id.get(current), "depends_on_task_ids", []):
                        if dep not in required:
                            required.add(dep)
                            pending.append(dep)
                sections = self._fragment_sections(previous_snippets) if previous_snippets else {}
                previous_context = "\n".join(previous_snippets[section[0]:section[1]] for key, section in sections.items() if key in required)
            fixed_connections = [c.model_dump() for c in bundle.connections if c.task_id == subtask.id]
            contract_inputs = {"EXPECTED_CONTRACT": expected.model_dump(), "SHARED_SYMBOL_BINDINGS": bindings}
            if expected.process_kind == "instance" or fixed_connections:
                contract_inputs["CHILD_INTERFACES"] = interfaces
            if fixed_connections:
                contract_inputs["FIXED_CHILD_CONNECTIONS"] = fixed_connections
            prompt = stage5_subtask_codegen.build_prompt(
                task_id=task.task_id,
                module_name=module_name,
                current_subtask=current_subtask_json,
                module_skeleton=module_skeleton,
                selected_spec_blocks=selected_spec_blocks_json,
                module_interface_spec_blocks=module_interface_spec_blocks_json,
                previous_module_snippets=previous_context,
                global_defines_context=global_defines_context,
                planning_kg_context=planning_kg_context,
                # Runtime file paths, counters and character totals belong in
                # diagnostics below, not in every code-generation request.
                stage_context="",
                contract_inputs=contract_inputs,
            )
            if fixed_connections:
                prompt += "\nUse these fixed instance names and port-to-signal bindings; ports are named connections."
            if any(r.kind == "state_update" for r in expected.relations):
                prompt += ("\nState relations sample values before the active edge. applies_when=false makes no assertion "
                           "for that obligation; when applies_when=true, guard=false requires hold. Other obligations "
                           "still apply. Implement the complete specified priority, not an unconditional hold outside a partial rule.")
            prompt += "\nExpected requirements are fixed. Repair code rather than relaxing expectations. Function-local assignments are not shared module drives."
            repair_contexts[subtask.id] = prompt
            adapter = SubtaskCodeRepairAdapter(
                task_id=task.task_id, module=module_name, subtask=subtask, context=prompt,
                validator=lambda candidate, expected_module=module_name, expected_subtask=subtask: (
                    self._validate_subtask_code(
                        candidate,
                        task,
                        expected_module,
                        expected_subtask,
                    )
                ), contract_validator=self._contract_quality_issues,
            )
            inspections = []
            inspect_candidate = adapter.inspect
            def remember_inspection(raw, inspect_candidate=inspect_candidate, inspections=inspections):
                result = inspect_candidate(raw)
                inspections.append(result)
                return result
            adapter.inspect = remember_inspection
            legacy = {
                "policy": REPAIR_POLICY_VERSION, "task_id": task.task_id, "module": module_name,
                "subtask": subtask, "skeleton": module_skeleton,
                "spec_blocks": selected_blocks, "interface_blocks": supplemental_interface_blocks,
                "previous_snippets": previous_context, "global_defines": global_defines_context,
                "planning_kg": planning_kg_context,
            }
            try:
                legacy["planning_kg"] = self.planning_context_retriever.to_stage5_prompt_json(
                    planning_kg_source, subtask.spec_refs, max_chars=12000) if planning_kg_source is not None else ""
            except Exception as exc:
                self.logger.warning("[%s] Legacy KG reading view unavailable: %s", self.stage_name, exc)
                legacy["planning_kg"] = ""
            conditioning = {"version": GENERATION_CONTRACT_VERSION, "expected": expected, "symbols": bundle.symbols}
            if fixed_connections:
                conditioning['connections'] = fixed_connections
            legacy["generation_contract"] = fingerprint(conditioning)
            snapshot = source_snapshot(legacy=legacy, responsibility=responsibility, child_interfaces=child_interfaces,
                                       skeleton_document=skeleton_document)
            unit_fingerprint = fingerprint(snapshot)
            provenance = None
            artifact = None
            reusable_entry = (saved_by_task.get(subtask.id) if bundle.refinement_status == "complete"
                              else saved_entries[subtask_index] if reusable_prefix and subtask_index < len(saved_entries) else None)
            if reusable_entry is not None:
                entry = reusable_entry
                try:
                    if entry["subtask_id"] != subtask.id:
                        raise ValueError("Subtask identity changed")
                    if entry.get("fingerprint_version") == SOURCE_VERSION:
                        if fingerprint(entry.get("source_snapshot")) != entry.get("source_fingerprint"):
                            raise ValueError("Source snapshot checksum mismatch")
                        if entry.get("source_fingerprint") != unit_fingerprint:
                            canonical = copy.deepcopy(entry["source_snapshot"])
                            for key in ("parents", "children"):
                                if key in canonical.get("responsibility", {}):
                                    canonical["responsibility"][key] = sorted(canonical["responsibility"][key] or [])
                            if fingerprint(canonical) != unit_fingerprint:
                                raise ValueError("Source components changed: " + ", ".join(changed_components(entry.get("source_snapshot"), snapshot)))
                            provenance = {"kind": "canonical_dependency_order", "previous_source_fingerprint": entry["source_fingerprint"]}
                    else:
                        if self._source_evidence is None:
                            self._source_evidence = Stage5LogEvidence(self.workspace_root / "run.log")
                        provenance = self._source_evidence.proves_legacy(entry, legacy, responsibility, child_interfaces)
                        if provenance and skeleton_document is not None and not self._source_evidence.proves_full_skeleton(module_name):
                            provenance = None
                        if not provenance:
                            raise ValueError("Legacy checkpoint lacks matching source evidence; regeneration required")
                    if entry["artifact_fingerprint"] != fingerprint(entry["artifact"]):
                        raise ValueError("Checkpoint artifact checksum mismatch")
                    cached = validate_model(SubtaskCodeArtifact, entry["artifact"])
                    errors = self._validate_subtask_code(cached, task, module_name, subtask)
                    errors.extend(issue.message for issue in adapter.inspect(entry["artifact"]).issues)
                    if errors:
                        raise ValueError("; ".join(errors))
                    artifact = cached
                    migrated_sources = migrated_sources or provenance is not None
                    self.logger.info("[%s] Reusing validated subtask %s/%s", self.stage_name, module_name, subtask.id)
                except (ValueError, KeyError, TypeError) as exc:
                    self.logger.info("[%s] Subtask %s invalidated: %s", self.stage_name, subtask.id, exc)
            reused_code = artifact is not None
            if artifact is None:
                if reuse_only:
                    raise StageGenerationError(f"Subtask checkpoint is stale: {subtask.id}")
                self.logger.info("[%s] Generating %s/%s into %s", self.stage_name, module_name, subtask.id, workspace_file)
                self._log_stage_input(prompt=prompt, images=[], stage_context=stage_context)
                reusable_prefix = False
                try:
                    artifact = self._invoke_local_repair(
                        prompt=prompt, images=[], adapter=adapter,
                        max_attempts=max(self.max_parse_attempts, self.max_quality_attempts),
                    ).artifact
                except Exception as exc:
                    # Preserve a complete typed candidate even if explanation or
                    # style checks exhausted their budget. It is not a verified pass.
                    artifact = next((i.artifact for i in reversed(inspections) if i.artifact is not None
                        and not self._validate_subtask_code(i.artifact, task, module_name, subtask)), None)
                    if artifact is None:
                        failed_subtasks[subtask.id] = f"{type(exc).__name__}: {exc}"
                        self.logger.warning("[%s] %s/%s unavailable; continuing tasks: %s", self.stage_name, module_name, subtask.id, exc)
                        self._commit_with_continuation(module_name=module_name, task_id=task.task_id,
                            entries=accepted_entries, fragments=previous_snippets, contracts=contract_entries,
                            input_fingerprint=str(partial_artifacts.get("stage5_input_fingerprint") or ""), complete=False)
                        continue
                    failed_subtasks[subtask.id] = f"Candidate retained after repair exhaustion: {exc}"
            # Recheck cached code with today's checker, independently of model explanation.
            try:
                artifact, evidence = self._check_and_repair_fragment(
                    artifact, expected, bundle, subtask, prompt, previous_snippets, task,
                    reuse_only=reuse_only, defer_behavior=reused_code)
            except Exception as exc:
                from ..schemas.generation_contracts import ObservedFragmentContract
                observed = ObservedFragmentContract(code_fingerprint=fingerprint(artifact.code),
                    diagnostics=[f"Independent analysis unavailable: {type(exc).__name__}: {exc}"])
                report = check_observed(bundle, observed, task_id=subtask.id)
                report.tool_errors.append(str(exc))
                evidence = {"expected": expected.model_dump(), "observed": observed.model_dump(), "checks": report.model_dump()}
                self.logger.warning("[%s] Independent fragment analysis failed; task continues: %s", self.stage_name, exc)
            self._fragment_evidence[module_name][subtask.id] = evidence
            if artifact.timing_obligation_ids:
                raise ValueError(
                    f"Stage5 generated non-empty retired timing fields for {module_name}/{subtask.id}"
                )
            updated_text = self._upsert_subtask_section(previous_snippets, subtask, artifact.code)
            contract_entries.append(
                self._contract_entry(
                    artifact=artifact,
                    subtask=subtask,
                )
            )
            accepted_entries.append({
                "subtask_id": subtask.id, "input_fingerprint": unit_fingerprint,
                "fingerprint_version": SOURCE_VERSION, "source_fingerprint": unit_fingerprint,
                "source_snapshot": snapshot, **({"migration_evidence": provenance} if provenance else {}),
                "artifact": model_dump(artifact), "artifact_fingerprint": fingerprint(model_dump(artifact)),
            })
            if not reuse_only:
                self._commit_with_continuation(
                    module_name=module_name, task_id=task.task_id, entries=accepted_entries,
                    fragments=updated_text, contracts=contract_entries,
                    input_fingerprint=str(partial_artifacts.get("stage5_input_fingerprint") or ""),
                    complete=len(accepted_entries) == len(module_plan.subtasks) and not failed_subtasks,
                    pending=([e for e in saved_entries if e["subtask_id"] not in {a["subtask_id"] for a in accepted_entries}]
                             if bundle.refinement_status == "complete" else saved_entries[len(accepted_entries):] if reusable_prefix else []),
                )
            previous_snippets = updated_text
            completed_subtasks.append(subtask.id)
            self._validated_subtasks_by_module[module_name] = list(completed_subtasks)

        # Deferred relations use real completed fragments, never fabricated stubs.
        # All refreshes share the same durable per-fragment repair budget.
        changed = False
        deferred_batch = self._deferred_behavior_batch(module_name, bundle, previous_snippets)
        for entry in accepted_entries:
            st = next(t for t in module_plan.subtasks if t.id == entry["subtask_id"])
            expected = next(t for t in bundle.tasks if t.task_id == st.id)
            if not expected.relations:
                continue
            try:
                candidate = validate_model(SubtaskCodeArtifact, entry["artifact"])
                others = self._upsert_subtask_section(previous_snippets, st, "")
                revised, evidence = self._check_and_repair_fragment(candidate, expected, bundle, st,
                    repair_contexts.get(st.id, ""), others, task, reuse_only=reuse_only, behavior_batch=deferred_batch)
                self._fragment_evidence[module_name][st.id] = evidence
                if revised.code != candidate.code:
                    changed = True
                    entry["artifact"] = model_dump(revised)
                    entry["artifact_fingerprint"] = fingerprint(entry["artifact"])
                    previous_snippets = self._upsert_subtask_section(previous_snippets, st, revised.code)
                    deferred_batch = self._deferred_behavior_batch(module_name, bundle, previous_snippets)
            except Exception as exc:
                self.logger.warning("[%s] Deferred checks unavailable for %s: %s", self.stage_name, st.id, exc)
        # A repaired producer invalidates all consumer evidence, including earlier tasks.
        if changed:
            for entry in accepted_entries:
                st = next(t for t in module_plan.subtasks if t.id == entry["subtask_id"])
                expected = next(t for t in bundle.tasks if t.task_id == st.id)
                if expected.relations:
                    try:
                        candidate = validate_model(SubtaskCodeArtifact, entry["artifact"])
                        _, evidence = self._check_and_repair_fragment(candidate, expected, bundle, st,
                            repair_contexts.get(st.id, ""), self._upsert_subtask_section(previous_snippets, st, ""),
                            task, reuse_only=True, behavior_batch=deferred_batch)
                        self._fragment_evidence[module_name][st.id] = evidence
                    except Exception as exc:
                        self.logger.warning("[%s] Consumer evidence refresh failed: %s", self.stage_name, exc)
        if any(t.relations for t in bundle.tasks):
            contract_entries = [self._contract_entry(artifact=validate_model(SubtaskCodeArtifact, e["artifact"]),
                subtask=next(t for t in module_plan.subtasks if t.id == e["subtask_id"])) for e in accepted_entries]
            if not reuse_only:
                self._commit_with_continuation(module_name=module_name, task_id=task.task_id,
                    entries=accepted_entries, fragments=previous_snippets, contracts=contract_entries,
                    input_fingerprint=str(partial_artifacts.get("stage5_input_fingerprint") or ""),
                    complete=len(accepted_entries) == len(module_plan.subtasks) and not failed_subtasks)

        if reuse_only:
            for evidence in self._fragment_evidence.get(module_name, {}).values():
                checks = evidence.get("checks", {})
                if (any(i["status"] == "fail" for i in checks.get("items", []))
                        and checks.get("repair_attempts", 0) < self.contract_config.fragment_repair_attempts):
                    raise StageGenerationError("Refreshed contract evidence requires remaining local repair budget")
            if previous_snippets != workspace_file.read_text(encoding="utf-8"):
                raise StageGenerationError("Checkpoint artifacts do not reproduce the fragment file")
            if contract_entries != contracts_payload.get("contracts"):
                # Check evidence is refreshed independently of generation sources.
                def generation_only(entry):
                    return {k: v for k, v in entry.items() if k not in {"observed", "checks"}}
                if [generation_only(e) for e in contract_entries] != [generation_only(e) for e in contracts_payload.get("contracts", [])]:
                    raise StageGenerationError("Checkpoint artifacts do not reproduce generation contracts")
                migrated_sources = True
            if migrated_sources:
                self._commit_subtasks(module_name=module_name, task_id=task.task_id, entries=accepted_entries,
                    fragments=previous_snippets, contracts=contract_entries,
                    input_fingerprint=str(partial_artifacts.get("stage5_input_fingerprint") or ""), complete=True)

        record_workspace = workspace_file
        if failed_subtasks:
            try:
                candidate = read_artifact(store.candidate_file(module_name, candidate_key))
                store.validate(candidate)
                record_workspace = self.workspace_root / candidate["bundle_path"] / f"{module_name}_fragments.v"
            except (OSError, ValueError, KeyError):
                pass
        return ModuleCodegenRecord(
            module=module_name,
            status="failed" if len(completed_subtasks) != len(module_plan.subtasks)
                or any("Persistence failure" in value for value in failed_subtasks.values()) else "completed",
            error="; ".join(f"{key}: {value}" for key, value in failed_subtasks.items()),
            failed_subtasks=failed_subtasks,
            workspace_file=str(record_workspace),
            completed_subtasks=completed_subtasks,
        )

    def _deferred_behavior_batch(self, module, bundle, fragments):
        try:
            return self._build_deferred_behavior_batch(module, bundle, fragments)
        except Exception as exc:
            self.logger.warning("[%s] Deferred batch setup unavailable: %s", self.stage_name, exc)
            return None

    def _build_deferred_behavior_batch(self, module, bundle, fragments):
        """Compile a completed module once, retaining per-task relation identities."""
        if not any(t.relations for t in bundle.tasks):
            return None
        from ..utils.generation_contracts import CHECKER_VERSION, _dependency_hashes
        frame = self._contract_frames.get(module, "")
        if not frame:
            return None
        code = frame.rsplit("endmodule", 1)[0] + "\n" + fragments + "\nendmodule\n"
        support = self._behavior_support.get(module, [])
        tool = shutil.which("verilator")
        stat = Path(tool).stat() if tool else None
        key = fingerprint({"code": code, "expected": bundle.contract_fingerprint, "checker": CHECKER_VERSION,
            "config": self.contract_config.behavior_options(), "support": _dependency_hashes(support),
            "tool": [tool, stat.st_size, stat.st_mtime_ns] if stat else None})
        layout = ArtifactLayout(self.workspace_root)
        path = layout.contract_refinement(module) / "behavior_batches" / f"{key}.json"
        expected_ids = {r.id for t in bundle.tasks for r in t.relations}
        try:
            saved = read_artifact(path)
            content = {k: v for k, v in saved.items() if k != "checksum"}
            if (saved.get("checksum") == fingerprint(content) and saved.get("key") == key
                    and {i["id"] for i in saved["items"]} == expected_ids
                    and not saved["errors"] and all(i["status"] in {"pass", "fail"} for i in saved["items"])):
                return saved
        except (OSError, ValueError, KeyError):
            pass
        trace = layout.contract_traces(module) / "fragments" / "batches" / key
        try:
            items, errors = run_behavior_checks(bundle, code, trace, phase="fragment_deferred",
                support_files=support, **self.contract_config.behavior_options())
            result = {"key": key, "items": [i.model_dump() for i in items], "errors": errors,
                "artifacts": [str(trace.relative_to(self.workspace_root))] if trace.is_dir() else []}
            atomic_write_json(path, {**result, "checksum": fingerprint(result)})
            return result
        except Exception as exc:
            self.logger.warning("[%s] Deferred behavior batch unavailable: %s", self.stage_name, exc)
            return None

    def _check_and_repair_fragment(self, artifact, expected, bundle, subtask, prompt, previous, task, *, reuse_only=False, behavior_batch=None, defer_behavior=False):
        from ..utils.contract_harness import ContractHarness
        from ..utils.generation_contracts import _dependency_hashes
        frame = self._contract_frames.get(artifact.module, "")
        batch_candidate = fingerprint(artifact.code)

        def check(candidate):
            observed = analyze_rtl(candidate.code, module_frame=frame,
                                   child_interfaces=self._child_interfaces.get(candidate.module))
            report = check_observed(bundle, observed, task_id=subtask.id)
            tool = shutil.which("verilator")
            stat = Path(tool).stat() if tool else None
            report.check_input_fingerprint = fingerprint({"code": candidate.code, "previous": previous,
                "expected": bundle.contract_fingerprint, "checker": report.checker_version,
                "config": self.contract_config.model_dump(), "frame": frame,
                "support": _dependency_hashes(self._behavior_support.get(candidate.module, [])),
                "tool": [tool, stat.st_size, stat.st_mtime_ns] if stat else None})
            if expected.relations and frame and (not (reuse_only or defer_behavior) or behavior_batch is not None):
                if behavior_batch is not None and fingerprint(candidate.code) == batch_candidate:
                    from ..schemas.generation_contracts import ContractCheckItem
                    report.check_input_fingerprint = fingerprint({"fragment": report.check_input_fingerprint,
                                                                 "batch": behavior_batch["key"]})
                    report.items.extend(ContractCheckItem.model_validate(i) for i in behavior_batch["items"]
                                        if i["task_id"] == subtask.id)
                    report.tool_errors.extend(behavior_batch["errors"])
                    report.artifacts.extend(behavior_batch["artifacts"])
                    return observed, report
                cached = self._cached_fragment_evidence.get(candidate.module, {}).get(subtask.id, {}).get("checks", {})
                if (cached.get("check_input_fingerprint") == report.check_input_fingerprint
                        and {i["id"] for i in cached.get("items", []) if i["method"] == "simulation"} == {r.id for r in expected.relations}
                        and all(i["status"] in {"pass", "fail"} for i in cached.get("items", []) if i["method"] == "simulation")):
                    from ..schemas.generation_contracts import ContractCheckItem
                    report.items.extend(ContractCheckItem.model_validate(i) for i in cached.get("items", []) if i["method"] == "simulation")
                    report.repair_attempts = cached.get("repair_attempts", 0)
                    report.artifacts = cached.get("artifacts", [])
                    return observed, report
                local = bundle.model_copy(deep=True)
                local.tasks = [expected]
                module_code = frame.rsplit("endmodule", 1)[0] + "\n" + previous + "\n" + candidate.code + "\nendmodule\n"
                trace = ArtifactLayout(self.workspace_root).contract_traces(artifact.module) / "fragments" / report.check_input_fingerprint
                items, errors = run_behavior_checks(local, module_code, trace,
                    phase="fragment", support_files=self._behavior_support.get(candidate.module, []),
                    **self.contract_config.behavior_options())
                report.items.extend(items)
                report.tool_errors.extend(errors)
                if trace.is_dir():
                    report.artifacts.append(str(trace.relative_to(self.workspace_root)))
            elif expected.relations:
                from ..schemas.generation_contracts import ContractCheckItem
                report.items.extend(ContractCheckItem(id=r.id, task_id=subtask.id, obligation_id=r.obligation_id,
                    method="simulation", status="unknown", source_refs=r.source_refs,
                    message="Deferred until completed-module behavior batch is available") for r in expected.relations)
            return observed, report

        observed, report = check(artifact)
        budget_key = fingerprint({"expected": bundle.contract_fingerprint, "task": subtask.model_dump(),
                                  "frame": frame})
        ledger_path = ArtifactLayout(self.workspace_root).contract_refinement(artifact.module) / "fragment_repairs" / f"{budget_key}.json"
        try:
            ledger = read_artifact(ledger_path)
            content = {k: v for k, v in ledger.items() if k != "checksum"}
            if ledger.get("checksum") != fingerprint(content):
                raise ValueError("Repair ledger checksum mismatch")
        except (OSError, ValueError) as exc:
            if ledger_path.exists():
                report.tool_errors.append(f"Repair ledger invalid; budget was not reset: {exc}")
                return artifact, {"expected": expected.model_dump(), "observed": observed.model_dump(), "checks": report.model_dump()}
            ledger = {"attempts": 0, "inflight": None}
        def save_ledger():
            content = {k: v for k, v in ledger.items() if k != "checksum"}
            atomic_write_json(ledger_path, {**content, "checksum": fingerprint(content)})
        while report.failures and not reuse_only and (ledger.get("inflight") or ledger["attempts"] < self.contract_config.fragment_repair_attempts):
            candidates = []
            def validate(payload):
                if isinstance(payload, dict) and set(payload) <= {"code", "contract"} and "code" in payload:
                    payload = {**model_dump(artifact), **payload}
                candidate = validate_model(SubtaskCodeArtifact, payload)
                errors = self._validate_subtask_code(candidate, task, artifact.module, subtask)
                if errors:
                    raise ValueError("; ".join(errors))
                current_observed, current_report = check(candidate)
                candidates.append((candidate, current_observed, current_report))
                return candidate
            if not ledger.get("inflight"):
                ledger["attempts"] += 1
                from ..utils.prompt_context import SHARED_INPUT_MARKER, expand_shared_context
                context = prompt
                if SHARED_INPUT_MARKER in prompt:
                    # Text after the JSON is fixed generation guidance; the
                    # structured fields carry all task-specific constraints.
                    encoded = prompt.split(SHARED_INPUT_MARKER, 1)[1]
                    wire, end = json.JSONDecoder().raw_decode(encoded)
                    context = expand_shared_context(wire)
                    context["GENERATION_RULES"] = stage5_subtask_codegen.SCHEMA_AND_RULES.split("Core rules:", 1)[1]
                    context["FRAGMENT_SEMANTICS"] = encoded[end:].strip()
                ledger["inflight"] = {"task_context": context, "candidate": model_dump(artifact),
                    "available_fragment_context": previous,
                    "check_report": report.model_dump(), "turn": ledger["attempts"]}
                save_ledger()
            harness = ContractHarness(self.llm_client, self.workspace_root, module=artifact.module,
                stage="stage5_contract_repair", max_repairs=0)
            try:
                artifact = harness.run(instructions="Repair the current fragment against the frozen expected contract. Return only {code: <complete repaired fragment>, contract: <updated local code contract>}. Identity, target and spec_refs are preserved by the program. Never weaken expectations. contract schema: " + json.dumps({"contract": SubtaskCodeArtifact.model_json_schema()["properties"]["contract"], "$defs": SubtaskCodeArtifact.model_json_schema().get("$defs", {})}),
                    context=ledger["inflight"], validate=validate)
                observed, report = check(artifact)
            except Exception as exc:
                self.logger.warning("[%s] Contract repair failed for %s; candidate continues: %s", self.stage_name, subtask.id, exc)
                if candidates:
                    artifact, observed, report = candidates[-1]
            ledger["inflight"] = None
            save_ledger()
        report.repair_attempts = max(report.repair_attempts, ledger["attempts"])
        return artifact, {"expected": expected.model_dump(), "observed": observed.model_dump(), "checks": report.model_dump()}

    def _checkpoint_file(self, module_name):
        return ArtifactLayout(self.workspace_root).stage5_checkpoint(module_name).resolve()

    def _commit_with_continuation(self, **kwargs):
        try:
            self._commit_subtasks(**kwargs)
        except OSError as exc:
            unit = kwargs["entries"][-1]["subtask_id"] if kwargs["entries"] else "checkpoint"
            self._failed_subtasks_by_module.setdefault(kwargs["module_name"], {})[unit] = f"Persistence failure: {exc}"
            self.logger.warning("[%s] Checkpoint persistence failed; continuing remaining tasks: %s", self.stage_name, exc)

    def _read_checkpoint(self, module_name, task_id=None):
        path = self._checkpoint_file(module_name)
        if not path.exists():
            return {}
        try:
            payload = read_artifact(path)
            if payload.get("schema_version") != "stage5_subtasks_v1" or payload.get("policy") != REPAIR_POLICY_VERSION:
                return {}
            if payload.get("module") != module_name or (task_id is not None and payload.get("task_id") != task_id):
                return {}
            if not isinstance(payload.get("subtasks"), list) or not all(isinstance(item, dict) for item in payload["subtasks"]):
                return {}
            if not isinstance(payload.get("pending_subtasks", []), list) or not all(isinstance(item, dict) for item in payload.get("pending_subtasks", [])):
                return {}
            if payload.get("bundle_path"):
                Stage5Store(self.workspace_root).validate(payload)
                publishing = artifact_dir(self.workspace_root, ".stage5_publish") / f"{module_name}.json"
                if publishing.exists():
                    Stage5Store(self.workspace_root).restore_aliases(payload)
                    publishing.unlink()
            return payload
        except (ValueError, TypeError, OSError) as exc:
            self.logger.info("[%s] Ignoring invalid checkpoint %s: %s", self.stage_name, path, exc)
            return {}

    @observed('tool', '保存RTL片段、契约与恢复检查点', tool='write_rtl', registered_tool=False,
              summarize=lambda _: '已保存当前候选片段及契约；是否通过仿真以关联检查为准。')
    def _commit_subtasks(self, *, module_name, task_id, entries, fragments, contracts, input_fingerprint, complete, pending=None):
        contract_payload = {"schema_version": "stage5_fragment_contracts_v1", "module": module_name,
                            "input_fingerprint": input_fingerprint, "contracts": contracts}
        failures = self._failed_subtasks_by_module.get(module_name, {})
        if failures:
            contract_payload["failed_subtasks"] = failures
        bundle = self._generation_bundles.get(module_name)
        if bundle is not None:
            contract_payload["expected_bundle"] = bundle.model_dump()
        checkpoint = {
            "schema_version": "stage5_subtasks_v1", "policy": REPAIR_POLICY_VERSION,
            "module": module_name, "task_id": task_id,
            "status": "completed" if complete else "in_progress",
            "input_fingerprint": input_fingerprint, "subtasks": entries,
            "pending_subtasks": [] if complete else (pending or []),
            "fragment_fingerprint": fingerprint(fragments),
            "contracts_fingerprint": fingerprint(contract_payload),
            "failed_subtasks": failures,
        }
        store = Stage5Store(self.workspace_root)
        marker = store.bundle(checkpoint, fragments, contract_payload)
        candidate_path = store.candidate_file(module_name, self._candidate_keys.get(module_name, "import"))
        store.write_marker(candidate_path, marker, writer=atomic_write_json)
        current = self._read_checkpoint(module_name, task_id)
        if current.get("status") == "completed" and not complete:
            return
        # Immutable bundles make a crash between alias writes recoverable from
        # the previous active marker. The marker changes only after all writes.
        publishing = artifact_dir(self.workspace_root, ".stage5_publish") / f"{module_name}.json"
        atomic_write_json(publishing, {"candidate": marker.get("bundle_path")})
        atomic_write_text(self._workspace_file(module_name), fragments)
        self._write_contracts_file(module_name, contracts, input_fingerprint=input_fingerprint)
        store.write_marker(self._checkpoint_file(module_name), marker, writer=atomic_write_json)
        publishing.unlink()

    def _contract_quality_issues(self, artifact):
        if artifact.contract is None:
            return []
        # Limit hard mismatches to simple assignment statements. The broad
        # extraction below is a diagnostic hint (e.g. <= in an if can be a
        # comparison), and must not manufacture contract obligations.
        obvious = set(re.findall(
            r"(?m)^\s*(?:assign\s+)?([A-Za-z_][A-Za-z0-9_$]*)\s*(?:\[[^\]]+\])?\s*(?:<=|(?<![=!<>])=(?![=]))",
            _strip_verilog_comments(artifact.code),
        ))
        missing = sorted(obvious - set(artifact.contract.writes))
        if missing:
            return [ArtifactIssue(
                "contract.writes", "contract_code_mismatch",
                f"Contract omits apparent assignment targets {missing}; review against code and source",
                expected=sorted(obvious), actual=list(artifact.contract.writes),
                category="hardware", unit_id=artifact.subtask_id,
            )]
        return []

    def _contract_entry(self, *, artifact: SubtaskCodeArtifact, subtask: ModulePlanSubtask) -> Dict[str, Any]:
        extracted = self._extract_fragment_contract(artifact.code)
        contract = model_dump(artifact.contract) if artifact.contract is not None else None
        return {
            "subtask_id": subtask.id,
            "target": subtask.target,
            "spec_refs": list(subtask.spec_refs),
            "timing_obligation_ids": [],
            "contract": contract,
            **self._fragment_evidence.get(artifact.module, {}).get(subtask.id, {}),
            "analysis": {
                "extracted_writes": extracted.writes,
                "extracted_reads": extracted.reads,
                "mode": "heuristic_hints_only",
                "timing_validation": "unverified",
            },
        }

    def _write_contracts_file(
        self,
        module_name: str,
        entries: List[Dict[str, Any]],
        *,
        input_fingerprint: str = "",
    ) -> Path:
        path = self._contracts_file(module_name)
        payload = {
            "schema_version": "stage5_fragment_contracts_v1",
            "module": module_name,
            "input_fingerprint": input_fingerprint,
            "contracts": entries,
        }
        bundle = self._generation_bundles.get(module_name)
        if bundle is not None:
            payload["expected_bundle"] = bundle.model_dump()
        failures = self._failed_subtasks_by_module.get(module_name, {})
        if failures:
            payload["failed_subtasks"] = failures
        from zerorepo.rtl_impl.compact_artifacts import write_artifact
        write_artifact(path, payload)
        return path

    def _contracts_file(self, module_name: str) -> Path:
        return ArtifactLayout(self.workspace_root).stage5_contracts(module_name).resolve()

    def _extract_fragment_contract(self, code: str) -> FragmentContract:
        text = _strip_verilog_comments(code)
        writes: set[str] = set()
        for match in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_$]*)\b\s*(?:\[[^\]]+\])?\s*(?:<=|(?<![=!<>])=(?![=]))", text):
            lhs = match.group(1)
            if lhs not in {"if", "for", "while", "case", "assign"}:
                writes.add(lhs)
        identifiers = {
            item
            for item in re.findall(r"\b[A-Za-z_][A-Za-z0-9_$]*\b", text)
            if item
            and item not in {
                "always",
                "assign",
                "begin",
                "end",
                "if",
                "else",
                "case",
                "endcase",
                "posedge",
                "negedge",
                "wire",
                "reg",
                "input",
                "output",
                "localparam",
                "parameter",
            }
            and not item[0].isdigit()
        }
        reads = sorted(identifiers - writes)
        if "posedge" in text or "negedge" in text:
            edge = "posedge" if "posedge" in text else "negedge"
            clk_match = re.search(rf"{edge}\s+([A-Za-z_][A-Za-z0-9_$]*)", text)
            clocking = f"{edge} {clk_match.group(1)}" if clk_match else edge
        elif re.search(r"\balways\s*@", text):
            clocking = "combinational"
        elif writes:
            clocking = "continuous_or_declaration"
        else:
            clocking = "declarations"
        return FragmentContract(
            writes=sorted(writes),
            reads=reads,
            clocking=clocking,
            reset_behavior="unknown",
            hold_behavior="unknown",
            latency="unknown",
            assumptions=[],
        )

    def build_prompt(self, task_input: PlannerTaskInput, partial_artifacts: Dict[str, Any], stage_context: Dict[str, Any]):
        raise NotImplementedError("Stage5Agent uses a custom per-subtask flow.")

    def validate_quality(
        self,
        artifact: Stage5CodegenArtifact,
        task_input: PlannerTaskInput,
        partial_artifacts: Dict[str, Any],
    ) -> List[str]:
        spec_blocks = self._get_spec_blocks_artifact(partial_artifacts)
        errors: List[str] = []
        if artifact.schema_version != "stage5_codegen_v1":
            errors.append("schema_version must remain stage5_codegen_v1")
        if artifact.task_id != task_input.task_id:
            errors.append(f"task_id must remain {task_input.task_id}")
        if artifact.status != "completed":
            errors.append(f"stage5 is {artifact.status}, not completed")
        if artifact.module_order != spec_blocks.module_order:
            errors.append("module_order must exactly match spec_blocks.module_order")
        if [item.module for item in artifact.module_files] != artifact.module_order:
            errors.append("module_files[].module must exactly match module_order")
        for record in artifact.module_files:
            if record.status != "completed":
                errors.append(f"{record.module}: {record.status}: {record.error}")
                continue
            if "stage4" in partial_artifacts:
                stage4 = self._get_stage4_artifact(partial_artifacts)
                plan_record = next((item for item in stage4.module_plan_files if item.module == record.module), None)
                if plan_record:
                    expected = [item.id for item in self._read_module_plan(plan_record.plan_file).subtasks]
                    official = record.completed_subtasks == ["official_copy"] and is_define_only_module(record.module, partial_artifacts.get("stage2"))
                    if record.completed_subtasks != expected and not official:
                        errors.append(f"{record.module}: completed_subtasks must cover the complete plan in order")
            path = Path(record.workspace_file)
            if path.name != f"{record.module}_fragments.v":
                errors.append(f"{record.module}: workspace_file must end with {record.module}_fragments.v")
            if path.parent.resolve() != ArtifactLayout(self.workspace_root).directory("fragments").resolve():
                errors.append(f"{record.module}: workspace_file must be under generate/fragments")
            if not path.exists():
                errors.append(f"{record.module}: workspace_file does not exist at {path}")
        return errors

    def _validate_subtask_code(
        self,
        artifact: SubtaskCodeArtifact,
        task: PlannerTaskInput,
        expected_module: str,
        expected_subtask: ModulePlanSubtask,
    ) -> List[str]:
        errors: List[str] = []
        if artifact.task_id != task.task_id:
            errors.append(f"task_id must equal {task.task_id}")
        if artifact.module != expected_module:
            errors.append(f"module must equal {expected_module}")
        if artifact.subtask_id != expected_subtask.id:
            errors.append(f"subtask_id must equal {expected_subtask.id}")
        if artifact.target != expected_subtask.target:
            errors.append(f"target must equal {expected_subtask.target}")
        if artifact.spec_refs != expected_subtask.spec_refs:
            errors.append(f"spec_refs must equal {expected_subtask.spec_refs}")
        if artifact.timing_obligation_ids:
            errors.append("timing_obligation_ids compatibility field must be empty")
        if not artifact.code.strip():
            errors.append("code must not be empty")
        if "```" in artifact.code:
            errors.append("code must not contain Markdown fences")
        if "STAGE5_SUBTASK_BEGIN" in artifact.code or "STAGE5_SUBTASK_END" in artifact.code:
            errors.append("code must not include stage5 subtask marker comments")
        code_without_comments = _strip_rhs_of_assignments(_strip_verilog_comments(artifact.code))
        if re.search(
            r"(?m)^\s*(?:wire|reg|integer)\b[^;]*\b[A-Za-z_][A-Za-z0-9_]*\s*(?:\[[^\]]+\]\s*)+[^;]*;",
            code_without_comments,
        ):
            errors.append("code must not use unpacked array declarations; flatten arrays into scalar signals")
        if re.search(r"\b[A-Za-z_][A-Za-z0-9_]*\s*\[[^\]]+\]\s*\[[^\]]+\]", code_without_comments):
            errors.append("code must not use multidimensional signal references; flatten arrays into scalar signals")
        if re.search(r"\b(?:generate|endgenerate|genvar)\b", code_without_comments):
            errors.append("code must not use generate/genvar; explicitly unroll repeated logic and instances")
        return errors

    def _validate_inputs(
        self,
        module_order: List[str],
        spec_by_module: Dict[str, ModuleSpecBlocks],
        plan_record_by_module: Dict[str, Any],
    ) -> None:
        missing_specs = [module for module in module_order if module not in spec_by_module]
        if missing_specs:
            raise ValueError(f"Stage5 missing spec blocks for modules: {missing_specs}")
        missing_plans = [module for module in module_order if module not in plan_record_by_module]
        if missing_plans:
            raise ValueError(f"Stage5 missing module plans for modules: {missing_plans}")

    @observed('tool', '读取模块实现计划', tool='read_context',
              summarize=lambda r: f'已读取{r.module}模块计划，包含{len(r.subtasks)}个局部任务。')
    def _read_module_plan(self, relative_or_absolute: str) -> ModulePlanArtifact:
        path = self._resolve_output_path(relative_or_absolute)
        with open(path, "r", encoding="utf-8") as f:
            payload = unpack_artifact(json.load(f))
        return validate_model(ModulePlanArtifact, payload)

    def _read_module_skeleton_context(self, record: Any | None) -> tuple[str, str | None]:
        if record is None:
            return "", None
        export_file = getattr(record, "export_file", None)
        if not export_file:
            raise ValueError("Module skeleton requires authoritative JSON")
        path = self._resolve_output_path(str(export_file))
        from ..schemas import ModuleSkeletonExport
        export = ModuleSkeletonExport.model_validate(read_artifact(path))
        return export.module_frame, str(path)

    @observed('tool', '读取模块骨架文件', tool='read_context',
              summarize=lambda r: f'已读取骨架正文{len(r)}字，按原文件提取模块框架。')
    def _read_skeleton_file(self, path: Path) -> str:
        return path.read_text(encoding='utf-8').replace('\r\n', '\n').strip()

    def _select_spec_blocks(self, module_spec: ModuleSpecBlocks, spec_refs: List[str]) -> List[Dict[str, str]]:
        block_by_id = {block.block_id: block for block in module_spec.blocks}
        missing = [block_id for block_id in spec_refs if block_id not in block_by_id]
        if missing:
            raise ValueError(f"{module_spec.module}: unknown spec_refs {missing}")
        return [
            {
                "block_id": block_id,
                "text": block_by_id[block_id].text,
            }
            for block_id in spec_refs
        ]

    def _select_interface_spec_blocks(self, module_spec: ModuleSpecBlocks) -> List[Dict[str, str]]:
        primary_matches = [block for block in module_spec.blocks if _is_primary_interface_spec_block(block.text)]
        selected = primary_matches or [block for block in module_spec.blocks if _is_interface_like_spec_block(block.text)][:1]
        return [
            {
                "block_id": block.block_id,
                "text": block.text,
            }
            for block in selected
        ]

    def _upsert_subtask_section(self, existing_text: str, subtask: ModulePlanSubtask, code: str) -> str:
        description = self._sanitize_marker_description(subtask.description)
        # Stage4 IDs include human block labels (spaces, punctuation, Unicode).
        # Encode only the HDL comment token; authoritative plan IDs stay intact.
        marker_id = quote(subtask.id, safe="._-~")
        section = (
            f"// STAGE5_SUBTASK_BEGIN {marker_id}: {description}\n"
            f"{code.strip()}\n"
            f"// STAGE5_SUBTASK_END {marker_id}\n"
        )
        sections = self._fragment_sections(existing_text)
        if subtask.id in sections:
            start, end, _ = sections[subtask.id]
            updated = existing_text[:start] + section + existing_text[end:]
        else:
            prefix = existing_text.rstrip()
            updated = f"{prefix}\n\n{section}" if prefix else section
        return updated.rstrip() + "\n"

    def _fragment_sections(self, text):
        sections = {}
        opened = None
        offset = 0
        outside = []
        for line in text.splitlines(keepends=True):
            begin = re.fullmatch(r"\s*// STAGE5_SUBTASK_BEGIN ([^\s:]+)(?::[^\n]*)?\s*", line)
            end = re.fullmatch(r"\s*// STAGE5_SUBTASK_END ([^\s:]+)\s*", line)
            if begin:
                unit = unquote(begin.group(1))
                if opened or unit in sections:
                    raise ValueError(f"Duplicate or nested Stage5 marker: {unit}")
                opened = (unit, offset, offset + len(line))
            elif end:
                if opened is None or opened[0] != unquote(end.group(1)):
                    raise ValueError("Mismatched Stage5 marker")
                sections[opened[0]] = (opened[1], offset + len(line), text[opened[2]:offset].strip())
                opened = None
            elif opened is None:
                outside.append(line)
            offset += len(line)
        if opened:
            raise ValueError(f"Unclosed Stage5 marker: {opened[0]}")
        if "".join(outside).strip():
            raise ValueError("Unexpected code outside Stage5 subtask markers")
        return sections

    def _sanitize_marker_description(self, description: str) -> str:
        collapsed = " ".join(description.replace("\r\n", "\n").split())
        return collapsed[:120]

    def _ensure_global_defines_copied(self, task: PlannerTaskInput, partial_artifacts: Dict[str, Any]) -> None:
        repo_skeleton = partial_artifacts.get("stage2") or partial_artifacts.get("repo_skeleton")
        if repo_skeleton is None:
            return
        canonical_entries = copy_e203_canonical_define_files(
            top_module=str(_get(repo_skeleton, "top_module", "") or ""),
            oracle_root=self.oracle_root,
            workspace_root=self.workspace_root,
            output_root=self.output_root,
        )
        for entry in canonical_entries:
            self.logger.info(
                "[%s] Copied canonical E203 defines %s -> %s",
                self.stage_name,
                entry.get("source"),
                entry.get("workspace_path"),
            )
        for module_name in self._detect_global_defines_modules(repo_skeleton):
            copied = copy_official_define_file(
                task=task,
                module_name=module_name,
                workspace_root=self.workspace_root,
                output_root=self.output_root,
            )
            if copied is not None:
                self.logger.info(
                    "[%s] Copied official global defines %s -> %s",
                    self.stage_name,
                    copied.get("source"),
                    copied.get("workspace_path"),
                )

    def _detect_global_defines_modules(self, repo_skeleton: Any) -> List[str]:
        modules = list(_get(repo_skeleton, "modules", []) or [])
        by_name = {str(_get(item, "module", "") or ""): item for item in modules}
        candidates: set[str] = set()
        for module_name, record in by_name.items():
            notes = " ".join(_get(record, "repo_notes", []) or []).lower()
            role = str(_get(record, "role", "") or "").lower()
            local_define_hint = any(
                marker in notes or marker in role
                for marker in ("not a synthesizable module", "provides constants", "global parameter", "global defines", "preprocessor define")
            )
            if module_name and (is_define_only_module(module_name, repo_skeleton) or local_define_hint):
                candidates.add(module_name)

        invariants = _get(repo_skeleton, "global_invariants", None)
        conventions = str(_get(invariants, "global_data_conventions", "") or "")
        lowered_conventions = conventions.lower()
        for module_name in by_name:
            lowered = module_name.lower()
            if lowered and lowered in lowered_conventions and ("define" in lowered or "constant" in lowered_conventions):
                candidates.add(module_name)
        return sorted(candidates)

    def _global_define_file_names(self) -> List[str]:
        manifest = read_global_defines_manifest(self.workspace_root)
        names: List[str] = []
        for item in manifest.get("global_define_files", []) or []:
            if not isinstance(item, dict) or not item.get("must_include"):
                continue
            name = str(item.get("name") or item.get("module") or "")
            if name:
                names.append(name)
        return names

    def _build_stage5_global_defines_summary(
        self,
        relevant_texts: List[str],
        max_chars: int = 6000,
    ) -> str:
        return build_stage5_global_defines_summary(
            self.workspace_root,
            relevant_texts=relevant_texts,
            max_chars=max_chars,
        )

    def _workspace_file(self, module_name: str) -> Path:
        return (artifact_dir(self.workspace_root, "fragments") / f"{module_name}_fragments.v").resolve()

    def _read_text_if_exists(self, path: Path) -> str:
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8").replace("\r\n", "\n")

    def _write_text(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.tmp")
        tmp_path.write_text(text, encoding="utf-8")
        tmp_path.replace(path)
        from zerorepo.rtl_impl.material_observer import code_saved
        code_saved(path,'fragment')

    def _resolve_output_path(self, relative_or_absolute: str) -> Path:
        path = Path(relative_or_absolute)
        if path.is_absolute() or self.output_root is None:
            return path
        return (self.output_root / path).resolve()

    def _default_workspace_root(self) -> Path:
        return (self.output_root or Path(".")).resolve()

    def _get_stage4_artifact(self, partial_artifacts: Dict[str, Any]) -> Stage4ModulePlansArtifact:
        candidate = partial_artifacts.get("stage4") or partial_artifacts.get("module_plans")
        if candidate is None:
            raise ValueError("Stage5 code generation requires partial_artifacts['stage4']")
        if isinstance(candidate, Stage4ModulePlansArtifact):
            return candidate
        return validate_model(Stage4ModulePlansArtifact, candidate)

    def _get_stage3_artifact(self, partial_artifacts: Dict[str, Any]) -> Stage3ModuleSkeletonArtifact | None:
        candidate = partial_artifacts.get("stage3")
        if candidate is None:
            return None
        if isinstance(candidate, Stage3ModuleSkeletonArtifact):
            return candidate
        return validate_model(Stage3ModuleSkeletonArtifact, candidate)

    def _get_spec_blocks_artifact(self, partial_artifacts: Dict[str, Any]) -> Stage4SpecBlocksArtifact:
        candidate = partial_artifacts.get("spec_blocks")
        if candidate is None:
            raise ValueError("Stage5 code generation requires partial_artifacts['spec_blocks']")
        if isinstance(candidate, Stage4SpecBlocksArtifact):
            return candidate
        return validate_model(Stage4SpecBlocksArtifact, candidate)


def _is_primary_interface_spec_block(text: str) -> bool:
    if not _is_interface_like_spec_block(text):
        return False
    heading = _first_nonempty_line(text).lower()
    if "interface" not in heading:
        return False
    prefix = heading.split("interface", 1)[0]
    return not re.search(r"\d+\.\d+", prefix)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _is_interface_like_spec_block(text: str) -> bool:
    normalized = text.lower()
    if "interface" not in normalized:
        return False
    has_table_headers = "direction" in normalized and "width" in normalized and (
        "signal" in normalized or "port" in normalized
    )
    has_port_rows = bool(re.search(r"\|\s*[a-zA-Z_][\w]*\s*\|\s*(?:input|output|inout)\b", normalized))
    return has_table_headers or has_port_rows


def _first_nonempty_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip().strip("*").strip()
        if stripped:
            return stripped
    return ""


def _strip_verilog_comments(text: str) -> str:
    without_block = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"//.*", "", without_block)


def _find_top_level_equals(line: str) -> int:
    """Return position of first = that is not inside brackets/parens and not ==."""
    depth = 0
    for i, ch in enumerate(line):
        if ch in "[({":
            depth += 1
        elif ch in "])}":
            depth -= 1
        elif ch == "=":
            if depth == 0:
                if i + 1 < len(line) and line[i + 1] == "=":
                    continue
                return i
    return -1


def _strip_rhs_of_assignments(text: str) -> str:
    """Remove RHS of assignments so RHS array indexing like bar[INDEX]
    is not confused with unpacked array dimensions during quality validation."""
    result = []
    for line in text.splitlines():
        eq_pos = _find_top_level_equals(line)
        if eq_pos >= 0:
            result.append(line[:eq_pos] + ";")
        else:
            result.append(line)
    return "\n".join(result)


def _extract_module_frame_section(text: str) -> str:
    match = re.search(
        r"(?ms)^##\s+1\.\s+Module Frame\b.*?(?=^##\s+\d+\.\s+|\Z)",
        text,
    )
    if match:
        return match.group(0).strip()
    return text.strip()
