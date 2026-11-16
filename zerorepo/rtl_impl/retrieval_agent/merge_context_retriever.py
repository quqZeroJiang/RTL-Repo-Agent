from __future__ import annotations
from zerorepo.rtl_impl.process_observer import observed

import json
from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
from typing import Any

from pydantic import BaseModel

from .prompts import merge_context_select
from .schemas import MergeContextRetrievalResult
from .utils import block_id, block_text, blocks, interface_block_refs, repair_json_payload


class MergeContextRetriever:
    """Select module spec blocks needed by Stage6 merge."""

    def __init__(self, llm_client: Any, logger: Any | None = None, output_root=None):
        self.llm_client = llm_client
        self.logger = logger
        self.output_root = output_root

    @observed('tool', '检索RTL合并的规格与依赖上下文', tool='retrieve_spec_block',
              summarize=lambda r: f'选择{len(r.selected_spec_refs)}个规格引用、{len(r.kg_child_modules)}个子模块上下文；'+('使用降级结果。' if r.fallback_used else '已检查引用。'))
    def select_spec_refs(
        self,
        *,
        module_name: str,
        module_spec: Any,
        module_skeleton: str,
        generated_fragments: str,
        module_plan: Any | None = None,
        dependency_context: Any | None = None,
    ) -> MergeContextRetrievalResult:
        from zerorepo.rtl_impl.module_planner.utils.prompt_context import shared_input_prompt
        plan = self._json_ready(module_plan) or {}
        all_refs = [block_id(b) for b in blocks(module_spec)]
        required = set(interface_block_refs(module_spec))
        tasks = plan.get("subtasks", []) if isinstance(plan, dict) else []
        for task in tasks:
            required.update(task.get("spec_refs", []))
        required &= set(all_refs)
        # No model may drop sources already assigned to implementation tasks.
        # Remaining blocks are the ambiguous candidates for its selection.
        task_index = [{key: task[key] for key in ("id", "target", "description", "spec_refs", "depends_on_task_ids") if key in task}
                      for task in tasks]
        dependency_view = self._json_ready(dependency_context) or {}
        if isinstance(dependency_view, dict):
            dependency_view = {k: v for k, v in dependency_view.items() if k in {
                "module", "children", "instance_hints", "child_module_summaries", "cross_module_alignment", "global_defines_modules"}}
        fragment_view = generated_fragments
        try:
            from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
            observed = analyze_rtl(generated_fragments, module_frame=module_skeleton)
            if observed.complete:
                fragment_view = {"kind": "complete_static_index", "reads": observed.reads,
                    "writes": observed.writes, "declarations": observed.declarations,
                    "instances": observed.instances, "processes": observed.processes}
        except Exception:
            pass  # Uncertain parsing retains all original candidate code.
        inputs = {"MODULE_NAME": module_name, "REQUIRED_SPEC_REFS": sorted(required),
                  "SPEC_BLOCK_CANDIDATES": [{"block_id": block_id(b), "text": block_text(b)}
                      for b in blocks(module_spec) if block_id(b) not in required],
                  "MODULE_SKELETON": module_skeleton,
                  "MODULE_PLAN": task_index if tasks else plan,
                  "DEPENDENCY_CONTEXT": dependency_view,
                  "GENERATED_FRAGMENTS": fragment_view}
        prompt = shared_input_prompt(merge_context_select.SCHEMA_AND_RULES +
            "\nREQUIRED_SPEC_REFS are already selected by task/interface ownership. Select additional blocks only where necessary; "
            "the program unions required refs into the result. SPEC_BLOCK_CANDIDATES contains additional blocks only; "
            "selected_spec_refs may be empty when no additions are needed. Do not reproduce specification bodies.", inputs)
        self._print_console(
            title=f"MERGE CONTEXT RETRIEVAL PROMPT [{module_name}]",
            body=(
                f"System Role:\n{merge_context_select.SYSTEM_ROLE}\n\n"
                f"User Prompt:\n{prompt}"
            ),
        )
        try:
            args = dict(system_prompt=merge_context_select.SYSTEM_ROLE, user_prompt=prompt, images=None)
            factory = getattr(self.llm_client, "request_options", None)
            if factory:
                args["request_options"] = factory(stage="stage6_retrieval", module=module_name,
                    output_root=self.output_root)
            raw = self.llm_client.complete(**args)
            self._print_console(
                title=f"MERGE CONTEXT RETRIEVAL RAW OUTPUT [{module_name}]",
                body=raw if isinstance(raw, str) else self._to_pretty_json(raw),
            )
            result = self._coerce_result(raw, required_refs=sorted(required))
            # Validate unknown IDs before union so invalid output still falls back.
            if set(result.selected_spec_refs) - set(all_refs):
                raise ValueError("Unknown selected specification refs")
            selected = set(result.selected_spec_refs) | required
            result.selected_spec_refs = [ref for ref in all_refs if ref in selected]
            self._validate_result(result, module_name=module_name, module_spec=module_spec)
            self._print_console(
                title=f"MERGE CONTEXT RETRIEVAL VALIDATED OUTPUT [{module_name}]",
                body=self._to_pretty_json(result),
            )
            return result
        except Exception as exc:  # noqa: BLE001 - retrieval fallback should preserve Stage6 behavior.
            if self.logger is not None:
                self.logger.warning(
                    "[merge_context_retrieval] Falling back to full spec for %s: %s",
                    module_name,
                    exc,
                )
            fallback = self.fallback_result(module_name=module_name, module_spec=module_spec, reason=str(exc))
            self._print_console(
                title=f"MERGE CONTEXT RETRIEVAL FALLBACK OUTPUT [{module_name}]",
                body=self._to_pretty_json(fallback),
            )
            return fallback

    def fallback_result(
        self,
        *,
        module_name: str,
        module_spec: Any,
        reason: str = "",
    ) -> MergeContextRetrievalResult:
        refs = [block_id(block) for block in blocks(module_spec)]
        return MergeContextRetrievalResult(
            module=module_name,
            selected_spec_refs=refs,
            use_kg_child_context=False,
            kg_child_modules=[],
            kg_child_context_reason="Retrieval failed; do not request extra KG child context during fallback.",
            code_gap_notes=[f"Retrieval failed; using full module spec. {reason}".strip()],
            selection_reason=["Fallback to full current-module spec blocks."],
            fallback_used=True,
        )

    def _coerce_result(self, raw: Any, *, required_refs=()) -> MergeContextRetrievalResult:
        if isinstance(raw, MergeContextRetrievalResult) and not required_refs:
            return raw
        if isinstance(raw, BaseModel):
            payload = raw.model_dump()
        else:
            payload = repair_json_payload(raw)
        if required_refs and isinstance(payload, dict):
            selected = payload.get("selected_spec_refs")
            if not isinstance(selected, list):
                raise ValueError("selected_spec_refs must explicitly list additional sources")
            payload = {**payload, "selected_spec_refs": list(dict.fromkeys([*selected, *required_refs]))}
        return MergeContextRetrievalResult.model_validate(payload)

    def _validate_result(
        self,
        result: MergeContextRetrievalResult,
        *,
        module_name: str,
        module_spec: Any,
    ) -> None:
        if result.schema_version != "merge_context_retrieval_v1":
            raise ValueError("schema_version must remain merge_context_retrieval_v1")
        if result.module != module_name:
            raise ValueError(f"module must equal {module_name}, got {result.module}")
        if result.fallback_used:
            raise ValueError("LLM result must not set fallback_used=true")
        valid_refs = {block_id(block) for block in blocks(module_spec)}
        unknown = [ref for ref in result.selected_spec_refs if ref not in valid_refs]
        if unknown:
            raise ValueError(f"unknown selected_spec_refs: {unknown}")
        if not result.selected_spec_refs:
            raise ValueError("selected_spec_refs must not be empty")
        interface_refs = interface_block_refs(module_spec)
        if interface_refs and not any(ref in result.selected_spec_refs for ref in interface_refs):
            raise ValueError(f"selected_spec_refs must include an interface block: {interface_refs}")

    def _format_spec_candidates(self, module_spec: Any) -> str:
        payload = [
            {
                "block_id": block_id(block),
                "text": block_text(block),
            }
            for block in blocks(module_spec)
        ]
        return self._to_pretty_json(payload)

    def _to_pretty_json(self, payload: Any) -> str:
        if payload is None:
            return ""
        return json.dumps(self._json_ready(payload), ensure_ascii=False, indent=2)

    def _print_console(self, *, title: str, body: str) -> None:
        if self.logger:
            self.logger.info("[%s] %s (%d chars)", type(self).__name__, title, len(body))
        root = getattr(self, "output_root", None)
        if root is not None and getattr(self.llm_client, "retention", "compact") == "full":
            path = ArtifactLayout(root).traces(getattr(self, "stage_name", "stage6_retrieval"), "events") / "retrieval.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"title": title, "body": body}, ensure_ascii=False) + "\n")

    def _json_ready(self, payload: Any) -> Any:
        if isinstance(payload, BaseModel):
            return payload.model_dump()
        if isinstance(payload, list):
            return [self._json_ready(item) for item in payload]
        if isinstance(payload, dict):
            return {key: self._json_ready(value) for key, value in payload.items()}
        if isinstance(payload, tuple):
            return [self._json_ready(item) for item in payload]
        if isinstance(payload, set):
            return sorted(self._json_ready(item) for item in payload)
        return payload
