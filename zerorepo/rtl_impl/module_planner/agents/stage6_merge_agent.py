from __future__ import annotations
from zerorepo.rtl_impl.compact_artifacts import read_artifact, unpack_artifact

from zerorepo.rtl_impl.artifact_layout import ArtifactLayout, artifact_dir

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from zerorepo.rtl_impl.debug_agent.sim_reviewer import check_syntax
from zerorepo.rtl_impl.kg_agent import KGRetriever
from zerorepo.rtl_impl.retrieval_agent import MergeContextRetrievalResult, MergeContextRetriever
from zerorepo.rtl_impl.retrieval_agent.utils import interface_block_refs

from ..prompts import stage6_merge
from ..schemas import (
    ModuleCodegenRecord,
    ModuleMergeRecord,
    ModulePlanArtifact,
    ModuleSpecBlocks,
    PlannerTaskInput,
    Stage2RepoSkeletonArtifact,
    Stage3ModuleSkeletonArtifact,
    Stage4ModulePlansArtifact,
    Stage4SpecBlocksArtifact,
    Stage5CodegenArtifact,
    Stage6MergeArtifact,
)
from .base import BaseStageAgent, model_dump, validate_model
from ..utils.artifact_store import atomic_write_json
from ..utils.local_repair import fingerprint
from ..utils.generation_contracts import plan_composition, check_module, load_bundle, binding_view
from ..schemas.generation_contracts import GenerationContractConfig
from .global_defines import (
    build_global_defines_context,
    copy_e203_canonical_define_files,
    copy_official_define_file,
    is_define_only_module,
    read_global_defines_manifest,
)
from .stage6_semantic_merge import (
    MergeJournal,
    SemanticMergeState,
    Stage6MergeRunner,
    Stage6MergeTools,
)


class Stage6MergeAgent(BaseStageAgent):
    stage_name = "stage6_merge"
    output_model = Stage6MergeArtifact
    system_role = stage6_merge.SYSTEM_ROLE
    workspace_dirname = "workspace"
    merge_retrieval_dirname = "merge_retrieval_json"
    merge_child_context_dirname = "merge_child_context_json"
    child_full_code_max_lines = 200
    child_full_code_max_chars = 12000

    def __init__(
        self,
        llm_client,
        context_provider=None,
        artifact_sink=None,
        logger=None,
        output_root: str | Path | None = None,
        workspace_root: str | Path | None = None,
        kg_service: Any | None = None,
        planning_context_retriever: Any | None = None,
        oracle_root: str | Path = "/home/mokita/RealBench",
        generation_contracts: dict | None = None,
    ):
        super().__init__(llm_client, context_provider, artifact_sink, logger)
        self.output_root = Path(output_root) if output_root is not None else None
        self.workspace_root = Path(workspace_root) if workspace_root is not None else self._default_workspace_root()
        self.merge_context_retriever = MergeContextRetriever(llm_client=self.llm_client, logger=self.logger, output_root=self.output_root)
        self.kg_service = kg_service
        self.planning_context_retriever = planning_context_retriever
        self.oracle_root = Path(oracle_root).expanduser()
        self.contract_config = GenerationContractConfig.model_validate(generation_contracts or {})
        self._contract_files = {}
        self.kg_retriever = (
            KGRetriever(kg_service)
            if kg_service is not None and getattr(kg_service, "is_enabled", lambda: False)()
            else None
        )

    def run(
        self,
        task_input: Any,
        partial_artifacts: Dict[str, Any],
    ) -> Stage6MergeArtifact:
        return self.run_incremental(task_input, partial_artifacts)

    def run_incremental(
        self,
        task_input: Any,
        partial_artifacts: Dict[str, Any],
        persist_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Stage6MergeArtifact:
        task = task_input if isinstance(task_input, PlannerTaskInput) else validate_model(PlannerTaskInput, task_input)
        spec_blocks = self._get_spec_blocks_artifact(partial_artifacts)
        stage5 = self._get_stage5_artifact(partial_artifacts)
        stage5_by_module = {item.module: item for item in stage5.module_files}
        try:
            self._ensure_global_defines_copied(task, partial_artifacts)
        except Exception as exc:
            self.logger.warning("[%s] Global definitions unavailable; continuing modules: %s", self.stage_name, exc)

        records: List[ModuleMergeRecord] = []
        for module_name in spec_blocks.module_order:
            try:
                record = stage5_by_module.get(module_name) or ModuleCodegenRecord(module=module_name,
                    status="failed", error="Missing Stage5 record", workspace_file=str(artifact_dir(self.workspace_root, "fragments") / f"{module_name}_fragments.v"))
                records.append(self.run_module(task, partial_artifacts, module_name, record))
            except Exception as exc:
                self.logger.warning("[%s] %s failed; continuing: %s", self.stage_name, module_name, exc)
                records.append(ModuleMergeRecord(module=module_name, status="failed", error=str(exc)))

        artifact = Stage6MergeArtifact(
            task_id=task.task_id,
            module_order=list(spec_blocks.module_order),
            module_files=records,
        )
        quality_errors = self.validate_quality(artifact, task, partial_artifacts)
        if quality_errors:
            self.logger.warning(
                "[%s] Final quality check has issues (non-fatal, continuing): %s",
                self.stage_name,
                quality_errors,
            )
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
        stage5_record: ModuleCodegenRecord | Dict[str, Any],
    ) -> ModuleMergeRecord:
        task = task_input if isinstance(task_input, PlannerTaskInput) else validate_model(PlannerTaskInput, task_input)
        record = (
            stage5_record
            if isinstance(stage5_record, ModuleCodegenRecord)
            else validate_model(ModuleCodegenRecord, stage5_record)
        )
        if record.module != module_name:
            raise ValueError(f"Stage6 expected fragments for `{module_name}`, got `{record.module}`")

        spec_blocks = self._get_spec_blocks_artifact(partial_artifacts)
        repo_skeleton = self._get_repo_skeleton_artifact(partial_artifacts)
        if is_define_only_module(module_name, repo_skeleton):
            entry = copy_official_define_file(
                task=task,
                module_name=module_name,
                workspace_root=self.workspace_root,
                output_root=self.output_root,
            )
            if entry is not None:
                return ModuleMergeRecord(
                    module=module_name,
                    fragment_file=str(Path(record.workspace_file)),
                    merged_file=str(Path(entry["workspace_path"])),
                )

        try:
            self._ensure_global_defines_copied(task, partial_artifacts)
        except Exception as exc:
            self.logger.warning("[%s] Global definitions unavailable; merge continues: %s", self.stage_name, exc)
        stage3 = self._get_stage3_artifact(partial_artifacts)
        spec_by_module = {item.module: item for item in spec_blocks.modules}
        skeleton_by_module = {item.module: item for item in stage3.module_records} if stage3 is not None else {}
        if module_name not in spec_by_module:
            raise ValueError(f"Stage6 missing spec blocks for `{module_name}`")

        module_skeleton, module_skeleton_file = self._read_module_skeleton_context(skeleton_by_module.get(module_name))
        fragment_file = Path(record.workspace_file) if record.workspace_file else artifact_dir(self.workspace_root, "fragments") / f"{module_name}_fragments.v"
        if not fragment_file.exists():
            self._write_text(fragment_file, "")
        generated_fragments = fragment_file.read_text(encoding="utf-8").replace("\r\n", "\n")
        dependency_context = self._build_dependency_context(module_name, partial_artifacts)
        module_plan = self._read_module_plan_context(module_name, partial_artifacts)
        composition = None
        self._contract_files.pop(module_name, None)
        try:
            layout = ArtifactLayout(self.workspace_root)
            bundle = load_bundle(layout.generation_contract_bundle(module_name))
            self._contract_files[module_name] = None
            try:
                candidate_sidecar = fragment_file.with_name(f"{module_name}_contracts.json")
                sidecar_path = candidate_sidecar if candidate_sidecar.is_file() else layout.stage5_contracts(module_name)
                sidecar = read_artifact(sidecar_path)
                if sidecar.get("expected_bundle", {}).get("contract_fingerprint") != bundle.contract_fingerprint:
                    raise ValueError("Fragment contract evidence belongs to a different expected contract")
                entries = sidecar.get("contracts", [])
                self._contract_files[module_name] = sidecar_path
            except (OSError, ValueError):
                entries = []
            composition = plan_composition(self.llm_client, self.workspace_root, bundle, entries, generated_fragments)
        except Exception as exc:
            self.logger.warning("[%s] Composition analysis unavailable for %s; merge continues: %s", self.stage_name, module_name, exc)
        retrieval_key = fingerprint({"version": "stage6_retrieval_sources_v1", "module": module_name,
            "spec": spec_by_module[module_name], "skeleton": module_skeleton,
            "fragments": generated_fragments, "plan": module_plan, "dependencies": dependency_context})
        retrieval_result = self._read_merge_retrieval_if_valid(
            module_name=module_name,
            module_spec=spec_by_module[module_name],
            fragment_file=fragment_file,
            expected_key=retrieval_key,
        )
        if retrieval_result is None:
            try:
                retrieval_result = self.merge_context_retriever.select_spec_refs(
                    module_name=module_name, module_spec=spec_by_module[module_name],
                    module_skeleton=module_skeleton, generated_fragments=generated_fragments,
                    module_plan=module_plan, dependency_context=dependency_context)
            except Exception as exc:
                retrieval_result = MergeContextRetrievalResult(module=module_name,
                    selected_spec_refs=[b.block_id for b in spec_by_module[module_name].blocks],
                    fallback_used=True, code_gap_notes=[f"Retrieval unavailable: {exc}; using full module specifications"])
            self._write_json(self._merge_retrieval_file(module_name), model_dump(retrieval_result))
            self._write_merge_cache_stamp(module_name, "spec", retrieval_key, model_dump(retrieval_result))
        else:
            self.logger.info(
                "[%s] Resume reused merge retrieval for %s from %s",
                self.stage_name,
                module_name,
                self._merge_retrieval_file(module_name),
            )

        child_key = fingerprint({"retrieval": retrieval_result, "dependencies": dependency_context})
        kg_child_context = self._read_merge_child_context_if_valid(
            module_name=module_name,
            retrieval_file=self._merge_retrieval_file(module_name),
            expected_key=child_key,
        )
        if kg_child_context is None:
            kg_child_context = self._build_kg_child_context_from_retrieval_decision(
                module_name,
                dependency_context,
                retrieval_result,
            )
            self._write_json(self._merge_child_context_file(module_name), kg_child_context)
            self._write_merge_cache_stamp(module_name, "children", child_key, kg_child_context)
        else:
            self.logger.info(
                "[%s] Resume reused merge child context for %s from %s",
                self.stage_name,
                module_name,
                self._merge_child_context_file(module_name),
            )
        module_spec = self._format_module_spec_by_refs(
            spec_by_module[module_name],
            retrieval_result.selected_spec_refs,
        )
        planning_kg_context = ""
        if self.planning_context_retriever is not None:
            try:
                context = self.planning_context_retriever.get_module_context(
                    module_name,
                    require_spec=True,
                    require_skeleton=True,
                    require_plan=True,
                    include_code_interface=True,
                    expected_fingerprints={
                        "spec_context": str(getattr(stage3, "input_fingerprint", "") or ""),
                        "skeleton": str(getattr(stage3, "input_fingerprint", "") or ""),
                        "plan": str(
                            getattr(self._get_stage4_artifact(partial_artifacts), "input_fingerprint", "") or ""
                        ),
                    },
                )
                planning_kg_context = self.planning_context_retriever.to_prompt_json(context)
            except Exception as exc:
                self.logger.warning(
                    "[%s] Planning KG context unavailable for %s; using sidecars: %s",
                    self.stage_name,
                    module_name,
                    exc,
                )
        def build_fallback_prompt():
            from ..utils.prompt_context import shared_input_prompt
            def structured(text):
                try:
                    return json.loads(text)
                except (ValueError, TypeError):
                    return text
            inputs = {"MODULE_SPECIFICATION": module_spec, "MODULE_SKELETON": module_skeleton,
                "PLANNING_KG_CONTEXT": structured(planning_kg_context),
                "KG_CHILD_CONTEXT": kg_child_context if kg_child_context.get("retrieval_requested") else {},
                "GLOBAL_DEFINES_CONTEXT": dependency_context.get("global_defines_context", ""),
                "GENERATED_FRAGMENTS": generated_fragments}
            if composition:
                inputs.update(FROZEN_EXPECTED_CONTRACT=bundle.model_dump(), COMPOSITION_PLAN=composition.model_dump())
            if record.failed_subtasks or record.status != "completed":
                inputs["MISSING_OR_FAILED_FRAGMENTS"] = {"status": record.status, "error": record.error,
                    "tasks": record.failed_subtasks,
                    "instruction": "Complete missing planned behavior from specification, preserving fixed contracts."}
            return shared_input_prompt(stage6_merge.PROMPT_TEMPLATE.split("# MODULE SPECIFICATION", 1)[0], inputs,
                output_rule="Return only one complete Verilog module, with canonical signal names and no reference wrappers or Markdown.")
        prompt = build_fallback_prompt
        stage_context = {
            "task_id": task.task_id,
            "module": module_name,
            "fragment_file": str(fragment_file),
            "merged_file": str(self._merged_file(module_name)),
            "module_skeleton_file": module_skeleton_file,
            "module_spec_block_count": len(spec_by_module[module_name].blocks),
            "retrieval_selected_spec_refs": list(retrieval_result.selected_spec_refs),
            "retrieval_selected_spec_block_count": len(retrieval_result.selected_spec_refs),
            "retrieval_fallback_used": retrieval_result.fallback_used,
            "retrieval_use_kg_child_context": retrieval_result.use_kg_child_context,
            "retrieval_kg_child_modules": list(retrieval_result.kg_child_modules),
            "kg_child_context_child_count": len(kg_child_context.get("children", [])),
            "kg_child_context_enabled": bool(kg_child_context.get("kg_enabled")),
            "kg_child_context_requested": bool(kg_child_context.get("retrieval_requested")),
            "generated_fragments_chars": len(generated_fragments),
        }

        merged_file = self._merged_file(module_name)
        self.logger.info("[%s] Merging %s into %s", self.stage_name, module_name, merged_file)
        self._log_stage_input(prompt="Progressive semantic merge; full fallback context is constructed only if needed.", images=[], stage_context=stage_context)
        merged_code = self._invoke_semantic_merge(
            prompt=prompt,
            task=task,
            partial_artifacts=partial_artifacts,
            module_name=module_name,
            merged_file=merged_file,
            module_spec=module_spec,
            module_skeleton=module_skeleton,
            kg_child_context=(
                self._format_kg_child_context_for_prompt(kg_child_context)
                if kg_child_context.get("retrieval_requested")
                else ""
            ),
            global_defines_context=dependency_context.get("global_defines_context", ""),
            generated_fragments=generated_fragments,
            fragment_file=fragment_file,
        )
        self._write_text(merged_file, merged_code.rstrip() + "\n")
        self.check_contracts(module_name, merged_file, phase="post_merge", partial_artifacts=partial_artifacts,
                             repair_context=prompt)
        return ModuleMergeRecord(
            module=module_name,
            fragment_file=str(fragment_file),
            merged_file=str(merged_file),
        )

    def _contract_repair_budget(self, module_name, report):
        layout = ArtifactLayout(self.workspace_root)
        path = layout.contract_refinement(module_name) / "merge_repairs" / f"{report.contract_fingerprint}.json"
        def save(data):
            atomic_write_json(path, {**data, "checksum": fingerprint(data)})
        try:
            saved = read_artifact(path)
            data = {k: v for k, v in saved.items() if k != "checksum"}
            if (saved.get("checksum") != fingerprint(data)
                    or data.get("schema_version") != "merge_contract_repair_budget_v1"
                    or data.get("contract_fingerprint") != report.contract_fingerprint
                    or type(data.get("attempts")) is not int or data["attempts"] < 0):
                raise ValueError("Merge repair budget checksum mismatch; budget was not reset")
            return data, save
        except (OSError, ValueError):
            if path.exists():
                raise
        # Import retained request evidence once when upgrading an interrupted
        # generation. A transport retry has the same request directory.
        bundle_path = layout.generation_contract_bundle(module_name)
        created = bundle_path.stat().st_mtime_ns if bundle_path.is_file() else 0
        retained = []
        for status_path in (layout.case_root / "generate/traces/requests/stage6_contract_repair" / module_name).glob("*/status.json"):
            event = read_artifact(status_path)
            if created and event.get("updated_at_ns", 0) >= created:
                retained.append(str(status_path.relative_to(layout.case_root)))
        data = {"schema_version": "merge_contract_repair_budget_v1", "contract_fingerprint": report.contract_fingerprint,
                "attempts": max(report.repair_attempts, len(retained)), "retained_request_evidence": retained}
        save(data)
        return data, save

    def check_contracts(self, module_name, path, *, phase, partial_artifacts=None, repair_context=None,
                        repair_on_failure=False):
        """Common path for ReAct, raw fallback, resume, and post-debug evidence."""
        path = Path(path)
        if not path.is_file():
            return None
        try:
            support = self._lint_support_files(module_name, partial_artifacts) if partial_artifacts else []
            report = check_module(self.workspace_root, module_name, path.read_text(), phase=phase, support_files=support, config=self.contract_config)
            budget, save_budget = self._contract_repair_budget(module_name, report)
            if report.failures and repair_on_failure and repair_context is None:
                try:
                    bundle = load_bundle(ArtifactLayout(self.workspace_root).generation_contract_bundle(module_name))
                    _, renames = binding_view(ArtifactLayout(self.workspace_root), bundle)
                    specs = self._get_spec_blocks_artifact(partial_artifacts)
                    spec = next(s for s in specs.modules if s.module == module_name)
                    plan = self._read_module_plan_context(module_name, partial_artifacts)
                    repair_context = {"expected": bundle.model_dump(), "specifications": model_dump(spec),
                        "module_plan": model_dump(plan) if plan is not None else None, "physical_renames": renames}
                except Exception as exc:
                    report.tool_errors.append(f"Cannot build grounded repair context: {exc}")
            while report.failures and repair_context is not None and budget["attempts"] < self.contract_config.merge_repair_attempts:
                budget["attempts"] += 1
                save_budget(budget)  # Allocate before request; interruption cannot reset it.
                attempts = budget["attempts"]
                try:
                    options = self.llm_client.request_options(stage="stage6_contract_repair", module=module_name,
                        output_root=self.output_root, attempt=attempts)
                    from ..utils.prompt_context import SHARED_INPUT_MARKER, expand_shared_context, shared_input_prompt
                    if callable(repair_context):
                        repair_context = repair_context()
                    source_context = repair_context
                    if isinstance(source_context, str) and SHARED_INPUT_MARKER in source_context:
                        wire, _ = json.JSONDecoder().raw_decode(source_context.split(SHARED_INPUT_MARKER, 1)[1])
                        source_context = expand_shared_context(wire)
                    repair_prompt = shared_input_prompt(
                        "Repair against the frozen contract and original specifications. Preserve module interface, "
                        "planning obligations and Verilog style constraints. Never weaken expected requirements.",
                        {"SOURCE_CONTEXT": source_context, "CURRENT_MODULE": path.read_text(),
                         "INDEPENDENT_CONTRACT_FAILURES": [i.model_dump() for i in report.failures]},
                        output_rule="Return only the full repaired Verilog module; no Markdown or reference wrappers.")
                    raw = self.llm_client.complete(system_prompt=self.system_role, user_prompt=repair_prompt,
                        images=None, request_options=options)
                    if not isinstance(raw, str):
                        raise ValueError("Contract repair must return full RTL text")
                    candidate = self._extract_verilog_code(raw)
                    errors = self._validate_raw_merge_envelope(candidate, module_name)
                    if errors:
                        raise ValueError("; ".join(errors))
                    # Publish a complete candidate even when further repairs are
                    # needed; existing debug then receives its exact evidence.
                    self._write_text(path, candidate.rstrip() + "\n")
                    report = check_module(self.workspace_root, module_name, candidate.rstrip() + "\n", phase=phase, support_files=support, config=self.contract_config)
                except Exception as exc:
                    report.tool_errors.append(f"Contract repair attempt {attempts}: {type(exc).__name__}: {exc}")
            report.repair_attempts = max(report.repair_attempts, budget["attempts"])
            atomic_write_json(ArtifactLayout(self.workspace_root).contract_checks(module_name), report.model_dump())
            return report
        except Exception as exc:
            self.logger.warning("[%s] Contract checking unavailable for %s; continuing: %s", self.stage_name, module_name, exc)
            try:
                from ..schemas.generation_contracts import ContractCheckItem, ContractCheckReport
                from ..utils.generation_contracts import CHECKER_VERSION
                failed = ContractCheckReport(module=module_name, phase=phase,
                    code_fingerprint=fingerprint(path.read_text()), contract_fingerprint="unavailable",
                    checker_version=CHECKER_VERSION, tool_errors=[f"{type(exc).__name__}: {exc}"],
                    items=[ContractCheckItem(id="checker_unavailable", status="unknown", method="coverage", message=str(exc))])
                atomic_write_json(ArtifactLayout(self.workspace_root).contract_checks(module_name), failed.model_dump())
            except OSError:
                pass
            return None

    def build_prompt(self, task_input: PlannerTaskInput, partial_artifacts: Dict[str, Any], stage_context: Dict[str, Any]):
        raise NotImplementedError("Stage6MergeAgent uses a custom raw-Verilog flow.")

    def _invoke_semantic_merge(
        self,
        *,
        prompt: str | Callable[[], str],
        task: PlannerTaskInput,
        partial_artifacts: Dict[str, Any],
        module_name: str,
        merged_file: Path,
        module_spec: str,
        module_skeleton: str,
        kg_child_context: str,
        global_defines_context: str,
        generated_fragments: str,
        fragment_file: Path,
    ) -> str:
        manifest = read_global_defines_manifest(self.workspace_root)
        required_includes = [
            str(item.get("name"))
            for item in manifest.get("global_define_files", [])
            if isinstance(item, dict)
            and item.get("must_include")
            and str(item.get("name") or "").endswith((".v", ".sv"))
        ]
        contracts_file = self._contract_files.get(module_name, ArtifactLayout(self.workspace_root).stage5_contracts(module_name))
        draft_file = artifact_dir(self.workspace_root, "merge_drafts") / f"{module_name}_draft.v"

        # 读取 module_plan（如有）
        module_plan_str = ""
        try:
            plan_record = self._read_module_plan_context(module_name, partial_artifacts)
            if plan_record is not None:
                module_plan_str = json.dumps(model_dump(plan_record), indent=2, ensure_ascii=False)
        except Exception:
            module_plan_str = ""

        state = SemanticMergeState(
            artifact_layout=ArtifactLayout(self.workspace_root),
            module_name=module_name,
            merged_file=merged_file,
            draft_file=draft_file,
            fragment_file=fragment_file,
            contracts_file=contracts_file if contracts_file is not None and contracts_file.exists() else None,
            global_defines_manifest=manifest,
            required_includes=required_includes,
            lint_support_files=self._lint_support_files(module_name, partial_artifacts),
            module_spec=module_spec,
            module_skeleton=module_skeleton,
            module_plan=module_plan_str,
            kg_child_context=kg_child_context,
            global_defines_context=global_defines_context,
        )
        tools = Stage6MergeTools(state, logger=self.logger)

        def fallback(raw_override: str | None = None) -> str:
            return self._invoke_raw_with_repair(
                prompt() if callable(prompt) else prompt,
                task,
                partial_artifacts,
                module_name,
                merged_file,
                raw_override=raw_override,
            )

        # 检查前序模块是否已有 merge report（用于跨模块学习）
        learned_rules_available = False
        reports_dir = artifact_dir(self.workspace_root, "merge_reports")
        if reports_dir.is_dir():
            others = [p for p in reports_dir.glob("*.json") if p.stem != module_name]
            if others:
                learned_rules_available = True

        # 构建渐进式初始 prompt（仅索引）
        from zerorepo.rtl_impl.module_planner.prompts.stage6_merge import build_merge_initial_prompt

        initial_prompt = build_merge_initial_prompt(
            module_name=module_name,
            fragment_file=str(fragment_file),
            required_includes=required_includes,
            manifest=manifest,
            learned_rules_available=learned_rules_available,
        )
        composition_path = ArtifactLayout(self.workspace_root).composition_plan(module_name)
        if composition_path.is_file():
            initial_prompt += "\nRead composition_plan for the program plan and proposed actions. Read fragment_contracts and module_plan as needed for affected tasks; do not copy frozen evidence."

        # Create AgentScope model from the planner backend config instead of environment variables.
        from zerorepo.rtl_impl.debug_agent.adapters import debug_openai_config_from_planner_config
        from zerorepo.rtl_impl.debug_agent.model import make_formatter, make_openai_model

        try:
            llm_config = getattr(self.llm_client, "config", None)
            if llm_config is None:
                llm_config = getattr(getattr(self.llm_client, "backend", None), "config", None)
            cfg = debug_openai_config_from_planner_config(llm_config)
            model = make_openai_model(cfg)
            if hasattr(model, "observe_transport_requests"):
                model.observe_transport_requests()
            executor = getattr(self.llm_client, "executor", None)
            if executor is not None:
                model.request_recorder = lambda record: executor.record({
                    **record, "stage": "stage6_semantic_merge", "module": module_name,
                    "operation": "semantic_merge", "model": cfg.model, "provider": cfg.base_url})
            formatter = make_formatter(cfg.model, cfg.base_url)
        except Exception as exc:
            self.logger.warning(
                "[%s] Cannot create AgentScope model for %s; falling back to raw merge: %s",
                self.stage_name,
                module_name,
                exc,
            )
            return fallback(None)

        try:
            runner = Stage6MergeRunner(model, formatter, tools, logger=self.logger, max_steps=8)
            merged = runner.run(initial_prompt, fallback_raw_merge=fallback)
        except Exception as exc:
            self.logger.warning(
                "[%s] Semantic merge failed for %s; falling back to raw merge: %s",
                self.stage_name,
                module_name,
                exc,
            )
            merged = fallback(None)

        # 写 merge report
        report_path = artifact_dir(self.workspace_root, "merge_reports") / f"{module_name}_merge_report.json"
        try:
            report = tools.write_merge_report(report_path)
        except Exception as exc:
            self.logger.warning(
                "[%s] Failed to write semantic merge report for %s: %s",
                self.stage_name,
                module_name,
                exc,
            )
        return merged

    def validate_quality(
        self,
        artifact: Stage6MergeArtifact,
        task_input: PlannerTaskInput,
        partial_artifacts: Dict[str, Any],
    ) -> List[str]:
        spec_blocks = self._get_spec_blocks_artifact(partial_artifacts)
        errors: List[str] = []
        if artifact.schema_version != "stage6_merge_v1":
            errors.append("schema_version must remain stage6_merge_v1")
        if artifact.task_id != task_input.task_id:
            errors.append(f"task_id must remain {task_input.task_id}")
        if artifact.module_order != spec_blocks.module_order:
            errors.append("module_order must exactly match spec_blocks.module_order")
        if [item.module for item in artifact.module_files] != artifact.module_order:
            errors.append("module_files[].module must exactly match module_order")
        for record in artifact.module_files:
            if record.status != "completed":
                errors.append(f"{record.module}: {record.status}: {record.error or 'Missing failure/blocking reason'}")
                continue
            fragment_path = Path(record.fragment_file)
            merged_path = Path(record.merged_file)
            if fragment_path.name != f"{record.module}_fragments.v":
                errors.append(f"{record.module}: fragment_file must end with {record.module}_fragments.v")
            if merged_path.name != f"{record.module}.v":
                errors.append(f"{record.module}: merged_file must end with {record.module}.v")
            if merged_path.parent.resolve() != ArtifactLayout(self.workspace_root).rtl.resolve():
                errors.append(f"{record.module}: merged_file must be under generate/rtl")
            if not fragment_path.exists():
                errors.append(f"{record.module}: fragment_file does not exist at {fragment_path}")
            if not merged_path.exists():
                errors.append(f"{record.module}: merged_file does not exist at {merged_path}")
        return errors

    def _invoke_raw_with_repair(
        self,
        prompt: str,
        task: PlannerTaskInput,
        partial_artifacts: Dict[str, Any],
        module_name: str,
        rtl_path: Path,
        raw_override: str | None = None,
    ) -> str:
        """Call the LLM once and delegate syntax repair to the debug stage.

        Stage6 is responsible for producing a best-effort merged module.  Syntax
        repair is now handled by ModuleDebugRunner -> RepoReActRunner in
        repair_mode="syntax", where the agent can inspect files and apply
        controlled patches instead of asking Stage6 to regenerate the whole
        module.
        """
        del task
        self._ensure_toolchain_path()
        from zerorepo.rtl_impl.public_progress import public_step
        with public_step(self.stage_name, module=module_name, json_output=False):
            arguments = dict(system_prompt=self.system_role, user_prompt=prompt, images=None)
            options = getattr(self.llm_client, "request_options", None)
            if options:
                arguments["request_options"] = options(stage=self.stage_name, module=module_name,
                    output_root=self.output_root)
            raw = raw_override if raw_override is not None else self.llm_client.complete(**arguments)
        self._log_llm_raw_output(raw, attempt_label="initial")
        if not isinstance(raw, str):
            raise ValueError(
                f"Stage6 raw merge failed for {module_name}: LLM response must be a string, "
                f"got {type(raw).__name__}. Existing merged RTL was preserved."
            )
        code = self._extract_verilog_code(raw)
        stripped = code.strip()
        structural_errors = self._validate_raw_merge_envelope(stripped, module_name)
        if structural_errors:
            raise ValueError(
                f"Stage6 raw merge failed for {module_name}: "
                f"{'; '.join(structural_errors)}. Existing merged RTL was preserved."
            )

        self._write_text(rtl_path, stripped.rstrip() + "\n")
        try:
            syntax_correct, syntax_output = check_syntax(
                str(rtl_path), top_module=module_name,
                support_files=self._lint_support_files(module_name, partial_artifacts))
        except Exception as exc:
            syntax_correct, syntax_output = False, f"Syntax tool unavailable: {type(exc).__name__}: {exc}"
        if syntax_correct:
            self._write_stage6_syntax_diagnostic(
                module_name=module_name,
                rtl_path=rtl_path,
                status="pass",
                syntax_passed=True,
                syntax_output=syntax_output,
            )
            return stripped

        summarized = self._summarize_syntax_output(syntax_output)
        self.logger.warning(
            "[%s] Verilator syntax error for %s; delegating best-effort RTL to RepoReAct syntax repair: %s",
            self.stage_name,
            module_name,
            summarized[:200],
        )
        self._write_stage6_syntax_diagnostic(
            module_name=module_name,
            rtl_path=rtl_path,
            status="delegated_to_debug_syntax_repair",
            syntax_passed=False,
            syntax_output=syntax_output,
        )
        return stripped

    def _validate_raw_module(self, code: str, module_name: str) -> List[str]:
        """Reject structural forms that the Stage6 contract explicitly forbids."""
        errors = self._validate_raw_merge_envelope(code, module_name)
        if errors:
            return errors
        declarations = re.findall(r"(?m)^\s*(?:wire|reg|logic)\b[^;]*;", code)
        if any(re.search(r"\]\s*[A-Za-z_]\w*\s*\[", item) for item in declarations):
            errors.append("merged module must not contain an unpacked array declaration")
        if re.search(r"\b(?:generate|endgenerate|genvar)\b", code):
            errors.append("merged module must not contain generate/genvar constructs")
        return errors

    def _validate_raw_merge_envelope(self, code: str, module_name: str) -> List[str]:
        """Fail closed before a raw fallback response can replace persisted RTL."""
        errors: List[str] = []
        stripped = code.strip()
        if not stripped or stripped.lower() in {"none", "null"}:
            errors.append("merged module code must not be empty")
            return errors
        without_comments = re.sub(r"/\*.*?\*/|//[^\n]*", " ", stripped, flags=re.DOTALL)
        module_decl = re.search(
            rf"\bmodule\s+(?:(?:automatic|static)\s+)?{re.escape(module_name)}\b",
            without_comments,
        )
        if module_decl is None:
            errors.append(f"merged module must declare target module {module_name}")
        elif re.search(r"\bendmodule\b", without_comments[module_decl.end() :]) is None:
            errors.append("merged module must contain endmodule")
        return errors

    def _summarize_syntax_output(self, syntax_output: str) -> str:
        text = syntax_output
        try:
            from zerorepo.rtl_impl.debug_agent.bash_tools import CommandResult
            obj = CommandResult.model_validate_json(syntax_output)
            text = "\n".join(part for part in [obj.stdout, obj.stderr] if part)
        except Exception:  # noqa: BLE001
            text = syntax_output
        text = text.strip()
        if len(text) > 6000:
            text = text[:6000] + "\n...<snip>..."
        return text

    def _write_stage6_syntax_diagnostic(
        self,
        *,
        module_name: str,
        rtl_path: Path,
        status: str,
        syntax_passed: bool,
        syntax_output: str,
    ) -> None:
        if self.output_root is None:
            return
        self._write_json(
            (artifact_dir(self.output_root, "debug") / module_name / "reports" / "stage6_syntax_repair.json").resolve(),
            {
                "schema_version": "stage6_syntax_diagnostic_v1",
                "module": module_name,
                "status": status,
                "syntax_passed": bool(syntax_passed),
                "delegated_to": "ModuleDebugRunner.repo_react_syntax",
                "merged_file": str(rtl_path.relative_to(self.output_root.resolve())) if rtl_path.is_relative_to(self.output_root.resolve()) else str(rtl_path),
                "syntax_summary": self._summarize_syntax_output(syntax_output),
            },
        )

    def _ensure_toolchain_path(self) -> None:
        if shutil.which("verilator"):
            return
        candidates = [
            Path(os.environ["ZEROREPO_RTL_DEBUG_TOOLCHAIN_BIN"]).expanduser()
            if os.environ.get("ZEROREPO_RTL_DEBUG_TOOLCHAIN_BIN")
            else None,
            Path("/home/mokita/miniconda3/envs/realbench/bin"),
            Path("/home/mokita/miniconda3/bin"),
        ]
        for candidate in candidates:
            if candidate is None:
                continue
            verilator = candidate / "verilator"
            if verilator.is_file():
                os.environ["PATH"] = f"{candidate}{os.pathsep}{os.environ.get('PATH', '')}"
                return

    def _extract_verilog_code(self, raw: str) -> str:
        fenced_blocks = re.findall(
            r"```(?:verilog|systemverilog|sv)?\s*\n(.*?)```",
            raw,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if fenced_blocks:
            return fenced_blocks[0].strip()
        generic_blocks = re.findall(r"```\s*\n(.*?)```", raw, flags=re.DOTALL)
        if generic_blocks:
            return generic_blocks[0].strip()
        return raw.strip()

    def _format_module_spec(self, module_spec: ModuleSpecBlocks) -> str:
        return "\n\n".join(f"[{block.block_id}]\n{block.text}" for block in module_spec.blocks)

    def _format_module_spec_by_refs(self, module_spec: ModuleSpecBlocks, spec_refs: List[str]) -> str:
        block_by_id = {block.block_id: block for block in module_spec.blocks}
        selected_blocks = [block_by_id[block_id] for block_id in spec_refs if block_id in block_by_id]
        return "\n\n".join(f"[{block.block_id}]\n{block.text}" for block in selected_blocks)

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

    def _merged_file(self, module_name: str) -> Path:
        return (artifact_dir(self.workspace_root, "merged") / f"{module_name}.v").resolve()

    def _write_text(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.tmp")
        tmp_path.write_text(text, encoding="utf-8")
        tmp_path.replace(path)
        from zerorepo.rtl_impl.material_observer import code_saved
        code_saved(path,'module')

    def _write_json(self, path: Path, payload: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        tmp_path.replace(path)

    def _resolve_output_path(self, relative_or_absolute: str) -> Path:
        path = Path(relative_or_absolute)
        if path.is_absolute() or self.output_root is None:
            return path
        return (self.output_root / path).resolve()

    def _default_workspace_root(self) -> Path:
        return (self.output_root or Path(".")).resolve()

    def _merge_retrieval_file(self, module_name: str) -> Path:
        root = self.output_root if self.output_root is not None else Path(".")
        return (artifact_dir(root, self.merge_retrieval_dirname) / f"{module_name}.json").resolve()

    def _merge_child_context_file(self, module_name: str) -> Path:
        root = self.output_root if self.output_root is not None else Path(".")
        return (artifact_dir(root, self.merge_child_context_dirname) / f"{module_name}.json").resolve()

    def _read_merge_retrieval_if_valid(
        self,
        *,
        module_name: str,
        module_spec: ModuleSpecBlocks,
        fragment_file: Path,
        expected_key: str | None = None,
    ) -> MergeContextRetrievalResult | None:
        path = self._merge_retrieval_file(module_name)
        if not path.exists():
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = unpack_artifact(json.load(f))
            self._validate_merge_cache_stamp(module_name, "spec", expected_key, payload)
            result = validate_model(MergeContextRetrievalResult, payload)
            self._validate_cached_merge_retrieval(result, module_name=module_name, module_spec=module_spec)
            return result
        except Exception as exc:  # noqa: BLE001 - invalid cache should not block regeneration.
            self.logger.info(
                "[%s] Existing merge retrieval for %s is invalid; regenerating: %s",
                self.stage_name,
                module_name,
                exc,
            )
            return None

    def _validate_cached_merge_retrieval(
        self,
        result: MergeContextRetrievalResult,
        *,
        module_name: str,
        module_spec: ModuleSpecBlocks,
    ) -> None:
        if result.schema_version != "merge_context_retrieval_v1":
            raise ValueError("schema_version must remain merge_context_retrieval_v1")
        if result.module != module_name:
            raise ValueError(f"module must equal {module_name}, got {result.module}")
        if not result.selected_spec_refs:
            raise ValueError("selected_spec_refs must not be empty")
        valid_refs = {block.block_id for block in module_spec.blocks}
        unknown = [ref for ref in result.selected_spec_refs if ref not in valid_refs]
        if unknown:
            raise ValueError(f"unknown selected_spec_refs: {unknown}")
        interface_refs = interface_block_refs(module_spec)
        if interface_refs and not any(ref in result.selected_spec_refs for ref in interface_refs):
            raise ValueError(f"selected_spec_refs must include an interface block: {interface_refs}")

    def _read_merge_child_context_if_valid(
        self,
        *,
        module_name: str,
        retrieval_file: Path,
        expected_key: str | None = None,
    ) -> Dict[str, Any] | None:
        path = self._merge_child_context_file(module_name)
        if not path.exists():
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = unpack_artifact(json.load(f))
            self._validate_merge_cache_stamp(module_name, "children", expected_key, payload)
            if payload.get("schema_version") != "merge_child_context_v1":
                raise ValueError("schema_version must remain merge_child_context_v1")
            if payload.get("module") != module_name:
                raise ValueError(f"module must equal {module_name}, got {payload.get('module')}")
            return payload
        except Exception as exc:  # noqa: BLE001 - invalid cache should not block regeneration.
            self.logger.info(
                "[%s] Existing merge child context for %s is invalid; regenerating: %s",
                self.stage_name,
                module_name,
                exc,
            )
            return None

    def _merge_cache_stamp(self, module, kind):
        return ArtifactLayout(self.output_root or Path(".")).cache("stage6_retrieval") / f"{module}_{kind}.json"

    def _write_merge_cache_stamp(self, module, kind, key, payload):
        atomic_write_json(self._merge_cache_stamp(module, kind), {
            "source_fingerprint": key, "result_fingerprint": fingerprint(payload)})

    def _validate_merge_cache_stamp(self, module, kind, key, payload):
        stamp = read_artifact(self._merge_cache_stamp(module, kind))
        if not key or stamp["source_fingerprint"] != key or stamp["result_fingerprint"] != fingerprint(payload):
            raise ValueError("Merge cache source/content fingerprint mismatch")

    def _read_module_plan_context(
        self,
        module_name: str,
        partial_artifacts: Dict[str, Any],
    ) -> ModulePlanArtifact | None:
        stage4 = self._get_stage4_artifact(partial_artifacts)
        if stage4 is None:
            return None
        plan_records = {item.module: item for item in stage4.module_plan_files}
        record = plan_records.get(module_name)
        if record is None:
            return None
        path = self._resolve_output_path(record.plan_file)
        if not path.exists():
            self.logger.warning("[%s] Module plan sidecar is missing: %s", self.stage_name, path)
            return None
        with open(path, "r", encoding="utf-8") as f:
            payload = unpack_artifact(json.load(f))
        plan = validate_model(ModulePlanArtifact, payload)
        if plan.module != module_name:
            raise ValueError(f"Stage6 expected module plan for `{module_name}`, got `{plan.module}`")
        return plan

    def _build_dependency_context(self, module_name: str, partial_artifacts: Dict[str, Any]) -> Dict[str, Any]:
        repo_skeleton = self._get_repo_skeleton_artifact(partial_artifacts)
        if repo_skeleton is None:
            return {}
        module_by_name = {item.module: item for item in repo_skeleton.modules}
        module_record = module_by_name.get(module_name)
        if module_record is None:
            return {}
        child_modules = list(module_record.children)
        global_defines = self._detect_global_defines_modules(repo_skeleton, module_by_name)
        global_defines_context = build_global_defines_context(self.workspace_root)
        return {
            "module": module_name,
            "children": child_modules,
            "instance_hints": [model_dump(item) for item in module_record.instance_hints],
            "global_hierarchy": [model_dump(edge) for edge in repo_skeleton.global_invariants.hierarchy],
            "cross_module_alignment": list(repo_skeleton.global_invariants.cross_module_alignment),
            "child_module_summaries": [
                {
                    "module": child,
                    "file_path": module_by_name[child].file_path,
                    "role": module_by_name[child].role,
                    "kind": module_by_name[child].kind,
                }
                for child in child_modules
                if child in module_by_name
            ],
            "global_defines_modules": list(global_defines),
            "global_defines_context": global_defines_context,
        }

    def _lint_support_files(
        self,
        module_name: str,
        partial_artifacts: Dict[str, Any],
    ) -> list[str]:
        repo_skeleton = self._get_repo_skeleton_artifact(partial_artifacts)
        if repo_skeleton is None:
            return []
        module_by_name = {item.module: item for item in repo_skeleton.modules}
        pending = list(getattr(module_by_name.get(module_name), "children", []) or [])
        visited: set[str] = set()
        support_files: list[str] = []
        while pending:
            child = pending.pop(0)
            if child in visited or child == module_name:
                continue
            visited.add(child)
            child_record = module_by_name.get(child)
            if child_record is not None:
                pending.extend(list(child_record.children or []))
            merged_child = self._merged_file(child)
            if merged_child.is_file():
                support_files.append(str(merged_child.resolve()))
        return support_files

    def _ensure_global_defines_copied(self, task: PlannerTaskInput, partial_artifacts: Dict[str, Any]) -> None:
        repo_skeleton = self._get_repo_skeleton_artifact(partial_artifacts)
        if repo_skeleton is None:
            return
        canonical_entries = copy_e203_canonical_define_files(
            top_module=str(getattr(repo_skeleton, "top_module", "") or ""),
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
        module_by_name = {item.module: item for item in repo_skeleton.modules}
        for module_name in self._detect_global_defines_modules(repo_skeleton, module_by_name):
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

    def _detect_global_defines_modules(
        self, repo_skeleton: Any, module_by_name: Dict[str, Any]
    ) -> List[str]:
        """Identify modules that provide global constants/defines used by other modules."""
        candidates: set[str] = set()

        # 1. Extract module names from global_data_conventions text
        conventions = getattr(repo_skeleton.global_invariants, "global_data_conventions", "") or ""
        for mod_name in module_by_name:
            if mod_name in conventions:
                candidates.add(mod_name)

        # 2. Check repo_notes for defines/constants keywords
        define_keywords = {"defines", "constants", "provides constants", "not a synthesizable module"}
        for mod_name, record in module_by_name.items():
            notes = " ".join(getattr(record, "repo_notes", []) or []).lower()
            if any(kw in notes for kw in define_keywords):
                candidates.add(mod_name)

        # 3. Exclude the current module itself (it doesn't depend on its own defines)
        # and modules that are already children (they get separate KG context)
        return sorted(candidates)

    def _build_kg_child_context(self, module_name: str, dependency_context: Dict[str, Any]) -> Dict[str, Any]:
        child_modules = self._child_modules_from_dependency_context(module_name, dependency_context)
        return self._build_kg_child_context_for_modules(
            module_name=module_name,
            child_modules=child_modules,
            retrieval_requested=True,
            retrieval_reason="Direct KG child context build requested.",
        )

    def _build_kg_child_context_from_retrieval_decision(
        self,
        module_name: str,
        dependency_context: Dict[str, Any],
        retrieval_result: Any,
    ) -> Dict[str, Any]:
        all_child_modules = self._child_modules_from_dependency_context(module_name, dependency_context)
        selected_modules = [
            child
            for child in list(getattr(retrieval_result, "kg_child_modules", []) or [])
            if child in all_child_modules
        ]
        if getattr(retrieval_result, "use_kg_child_context", False) and not selected_modules:
            selected_modules = all_child_modules
        if not getattr(retrieval_result, "use_kg_child_context", False):
            return {
                "schema_version": "merge_child_context_v1",
                "module": module_name,
                "kg_enabled": self.kg_retriever is not None,
                "retrieval_requested": False,
                "retrieval_reason": str(getattr(retrieval_result, "kg_child_context_reason", "") or ""),
                "available_child_modules": all_child_modules,
                "requested_child_modules": [],
                "children": [],
            }
        return self._build_kg_child_context_for_modules(
            module_name=module_name,
            child_modules=selected_modules,
            retrieval_requested=True,
            retrieval_reason=str(getattr(retrieval_result, "kg_child_context_reason", "") or ""),
        )

    def _build_kg_child_context_for_modules(
        self,
        *,
        module_name: str,
        child_modules: List[str],
        retrieval_requested: bool,
        retrieval_reason: str,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "schema_version": "merge_child_context_v1",
            "module": module_name,
            "kg_enabled": self.kg_retriever is not None,
            "retrieval_requested": retrieval_requested,
            "retrieval_reason": retrieval_reason,
            "requested_child_modules": list(child_modules),
            "children": [],
        }
        if not child_modules:
            return payload
        if self.kg_retriever is None:
            payload["reason"] = "RTL KG is not enabled; child module context unavailable."
            return payload

        for child_module in child_modules:
            try:
                interface = self.kg_retriever.get_module_interface(child_module)
                child_context = self._child_context_from_interface(interface)
                self._attach_child_code_context(child_context)
                payload["children"].append(child_context)
            except Exception as exc:  # noqa: BLE001 - KG context should not block merge.
                if self.logger is not None:
                    self.logger.warning(
                        "[%s] KG child context lookup failed for %s -> %s: %s",
                        self.stage_name,
                        module_name,
                        child_module,
                        exc,
                    )
                fallback = {
                        "module": child_module,
                        "child_status": "planned",
                        "ports": [],
                        "parameters": [],
                        "file_path": "",
                        "final_rtl_path": "",
                        "simulation_status": "",
                        "simulation_passed": False,
                        "code_mode": "unavailable",
                        "full_code_included": False,
                        "lookup_error": str(exc),
                    }
                if self.planning_context_retriever is not None:
                    try:
                        planned = self.planning_context_retriever.get_module_context(
                            child_module,
                            require_skeleton=True,
                        )
                        fallback["planned_module"] = planned.get("module") or {}
                        fallback["planned_skeleton"] = planned.get("skeleton_artifact") or planned.get("skeleton") or {}
                        fallback["code_mode"] = "planned_skeleton_fallback"
                    except Exception as planning_exc:
                        fallback["planning_lookup_error"] = str(planning_exc)
                payload["children"].append(fallback)
        return payload

    def _child_modules_from_dependency_context(
        self,
        module_name: str,
        dependency_context: Dict[str, Any],
    ) -> List[str]:
        child_modules: List[str] = []
        for child in dependency_context.get("children", []) or []:
            child_name = str(child).strip()
            if child_name and child_name != module_name and child_name not in child_modules:
                child_modules.append(child_name)
        for hint in dependency_context.get("instance_hints", []) or []:
            if not isinstance(hint, dict):
                continue
            child_name = str(hint.get("module") or "").strip()
            if child_name and child_name != module_name and child_name not in child_modules:
                child_modules.append(child_name)
        return child_modules

    def _child_context_from_interface(self, interface: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "module": str(interface.get("module") or ""),
            "child_status": str(interface.get("child_status") or "candidate"),
            "ports": list(interface.get("ports") or []),
            "parameters": list(interface.get("parameters") or []),
            "file_path": str(interface.get("file_path") or ""),
            "module_path": str(interface.get("module_path") or ""),
            "final_rtl_path": str(interface.get("final_rtl_path") or ""),
            "simulation_status": str(interface.get("simulation_status") or ""),
            "simulation_passed": bool(interface.get("simulation_passed")),
            "module_start_line": interface.get("module_start_line"),
            "module_end_line": interface.get("module_end_line"),
        }

    def _attach_child_code_context(self, child_context: Dict[str, Any]) -> None:
        child_context["code_mode"] = "interface_only"
        child_context["full_code_included"] = False
        child_context["source_file_read"] = ""
        child_context["functional_summary"] = (
            "Use this child module by instantiation. Do not duplicate verified child internals in the parent module."
        )
        source_path = self._resolve_child_rtl_path(child_context)
        if source_path is None or not source_path.exists() or not source_path.is_file():
            child_context["interface_code"] = self._synthesize_interface_code(child_context)
            return

        text = source_path.read_text(encoding="utf-8", errors="ignore").replace("\r\n", "\n")
        module_code = self._extract_module_code(text, str(child_context.get("module") or ""))
        child_context["source_file_read"] = str(source_path)
        child_context["interface_code"] = self._extract_interface_code(module_code, child_context)
        is_verified = child_context.get("child_status") == "verified"
        small_enough = (
            len(module_code.splitlines()) <= self.child_full_code_max_lines
            and len(module_code) <= self.child_full_code_max_chars
        )
        if is_verified and small_enough:
            child_context["code_mode"] = "full"
            child_context["full_code_included"] = True
            child_context["full_code"] = module_code.strip()

    def _resolve_child_rtl_path(self, child_context: Dict[str, Any]) -> Path | None:
        for key in ("final_rtl_path", "file_path", "module_path"):
            raw_path = str(child_context.get(key) or "").strip()
            if not raw_path:
                continue
            path = Path(raw_path)
            if path.is_absolute():
                return path
            repo_path_value = getattr(self.kg_service, "repo_path", "") if self.kg_service is not None else ""
            repo_path = Path(repo_path_value) if repo_path_value else None
            if repo_path is not None:
                return (repo_path / raw_path).resolve()
        return None

    def _extract_module_code(self, text: str, module_name: str) -> str:
        if not module_name:
            return text
        pattern = re.compile(
            rf"(?ms)^\s*module\s+{re.escape(module_name)}\b.*?^\s*endmodule\b"
        )
        match = pattern.search(text)
        return match.group(0) if match else text

    def _extract_interface_code(self, module_code: str, child_context: Dict[str, Any]) -> str:
        lines = module_code.splitlines()
        interface_lines: List[str] = []
        in_header = False
        for line in lines:
            stripped = line.strip()
            if not in_header and re.match(r"^module\b", stripped):
                in_header = True
            if in_header:
                interface_lines.append(line)
                if stripped.endswith(");") or (stripped.endswith(";") and "(" not in stripped):
                    in_header = False
                continue
            if re.match(r"^(input|output|inout|parameter|localparam)\b", stripped):
                interface_lines.append(line)
                continue
            if re.match(r"^(assign|always|initial|function|task|endmodule)\b", stripped):
                break
        text = "\n".join(interface_lines).strip()
        return text or self._synthesize_interface_code(child_context)

    def _synthesize_interface_code(self, child_context: Dict[str, Any]) -> str:
        module_name = str(child_context.get("module") or "")
        ports = child_context.get("ports", []) or []
        parameters = child_context.get("parameters", []) or []
        lines = [f"module {module_name}("]
        port_names = [str(port.get("name") or "") for port in ports if isinstance(port, dict) and port.get("name")]
        for index, port_name in enumerate(port_names):
            suffix = "," if index < len(port_names) - 1 else ""
            lines.append(f"    {port_name}{suffix}")
        lines.append(");")
        for param in parameters:
            if not isinstance(param, dict):
                continue
            name = str(param.get("name") or "")
            value = str(param.get("value") or "")
            if name:
                assignment = f" = {value}" if value else ""
                lines.append(f"parameter {name}{assignment};")
        for port in ports:
            if not isinstance(port, dict):
                continue
            name = str(port.get("name") or "")
            direction = str(port.get("direction") or "")
            width = str(port.get("width") or "")
            if name:
                width_text = f" {width}" if width else ""
                lines.append(f"{direction or 'wire'}{width_text} {name};")
        lines.append("endmodule")
        return "\n".join(lines)

    def _format_kg_child_context_for_prompt(self, kg_child_context: Dict[str, Any]) -> str:
        prompt_payload = json.loads(json.dumps(kg_child_context, ensure_ascii=False))
        for child in prompt_payload.get("children", []) or []:
            if isinstance(child, dict):
                child.pop("raw_query", None)
        return json.dumps(prompt_payload, indent=2, ensure_ascii=False)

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
            raise ValueError("Stage6 merge requires partial_artifacts['spec_blocks']")
        if isinstance(candidate, Stage4SpecBlocksArtifact):
            return candidate
        return validate_model(Stage4SpecBlocksArtifact, candidate)

    def _get_stage5_artifact(self, partial_artifacts: Dict[str, Any]) -> Stage5CodegenArtifact:
        candidate = partial_artifacts.get("stage5")
        if candidate is None:
            raise ValueError("Stage6 merge requires partial_artifacts['stage5']")
        if isinstance(candidate, Stage5CodegenArtifact):
            return candidate
        return validate_model(Stage5CodegenArtifact, candidate)

    def _get_stage4_artifact(self, partial_artifacts: Dict[str, Any]) -> Stage4ModulePlansArtifact | None:
        candidate = partial_artifacts.get("stage4") or partial_artifacts.get("module_plans")
        if candidate is None:
            return None
        if isinstance(candidate, Stage4ModulePlansArtifact):
            return candidate
        return validate_model(Stage4ModulePlansArtifact, candidate)

    def _get_repo_skeleton_artifact(self, partial_artifacts: Dict[str, Any]) -> Stage2RepoSkeletonArtifact | None:
        candidate = partial_artifacts.get("stage2")
        if candidate is None:
            return None
        if isinstance(candidate, Stage2RepoSkeletonArtifact):
            return candidate
        return validate_model(Stage2RepoSkeletonArtifact, candidate)


def _extract_module_frame_section(text: str) -> str:
    match = re.search(
        r"(?ms)^##\s+1\.\s+Module Frame\b.*?(?=^##\s+\d+\.\s+|\Z)",
        text,
    )
    if match:
        return match.group(0).strip()
    return text.strip()
