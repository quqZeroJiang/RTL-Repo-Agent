"""The shared repository/module pipeline, using planning_compact_v1 exclusively."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, replace
import json
import logging
from pathlib import Path

from .schemas.common import PlannerTaskInput
from .schemas.compact import PLANNING_VERSION, ModuleResult, PipelineResult
from .agents.stage1_agent import Stage1Agent
from .agents.stage2_agent import Stage2Agent
from .agents.stage3_agent import Stage3Agent
from .agents.stage4_module_plan_agent import Stage4ModulePlanAgent
from .agents.stage5_agent import Stage5Agent
from .agents.stage6_merge_agent import Stage6MergeAgent
from .interfaces import NullPlanningArtifactSink, NullPlanningContextProvider
from .utils.llm_client import PlannerLLMClient
from .utils.compact_planning import (SourceIndex, PlanningEnvironmentError, dump, json_text,
                                    fingerprint, order_graph)
from .utils.artifact_store import atomic_write_json, atomic_write_text
from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
from zerorepo.rtl_impl.debug_agent.debug_runner import RtlDebugConfig
from zerorepo.rtl_impl.debug_agent.system_debug_runner import SystemDebugRunner
from zerorepo.rtl_impl.kg_agent.planning_graph import PlanningGraphWriter, PlanningContextRetriever

PIPELINE_POLICY_VERSION = PLANNING_VERSION


class PlannerRunner:
    def __init__(self, output_root='outputs', llm_config=None, llm_backend=None,
                 context_provider=None, artifact_sink=None, logger=None, debug_config=None,
                 kg_service=None, checkpoint_dir=None, request_policy=None, retrieval_limits=None,
                 artifacts=None, execution_policy=None, generation_contracts=None):
        if generation_contracts:
            raise ValueError('generation_contracts is retired in planning_compact_v1; use the frozen runtime for legacy contracts')
        self.output_root = Path(output_root).resolve()
        self.layout = ArtifactLayout(self.output_root)
        self.logger = logger or logging.getLogger('rtl_module_planner.runner')
        self.context_provider = context_provider or NullPlanningContextProvider()
        self.artifact_sink = artifact_sink or NullPlanningArtifactSink()
        self.llm_client = PlannerLLMClient(llm_config=llm_config, backend=llm_backend, request_policy=request_policy)
        self.llm_client.configure_execution(self.output_root, execution_policy)
        self.llm_client.retention = (artifacts or {}).get('retention', 'compact')
        self.kg_service = kg_service
        self.retrieval_limits = retrieval_limits or {}
        if int(self.retrieval_limits.get('chunk_chars', 6000)) < 1:
            raise ValueError('retrieval_limits.chunk_chars must be positive')
        self.checkpoint_dir = Path(checkpoint_dir) if checkpoint_dir else self.layout.checkpoint
        self.planning_graph_writer = PlanningGraphWriter(kg_service, self.output_root, self.logger) if (
            kg_service is not None and kg_service.is_enabled()) else None
        self.planning_context_retriever = PlanningContextRetriever(kg_service, self.output_root, self.logger) if self.planning_graph_writer else None
        for name, cls in [('stage1', Stage1Agent), ('stage2', Stage2Agent), ('stage3', Stage3Agent),
                          ('stage4_module_plans', Stage4ModulePlanAgent), ('stage5', Stage5Agent), ('stage6', Stage6MergeAgent)]:
            agent = cls(self.llm_client, self.context_provider, self.artifact_sink, self.logger)
            agent.output_root = self.output_root
            agent.planning_version = PLANNING_VERSION
            agent.layout = self.layout
            agent.compact_tools = self._tool
            agent.compact_fragment_completed = self._fragment_completed
            setattr(self, name, agent)
        config = debug_config or RtlDebugConfig.from_env()
        if debug_config is None and llm_config is not None:
            from zerorepo.rtl_impl.debug_agent.adapters import debug_openai_config_from_planner_config
            config = replace(config, openai_config=debug_openai_config_from_planner_config(llm_config))
        self.debug_config = config
        self.system_debug_runner = SystemDebugRunner(config=config, workspace_root=self.output_root,
            output_root=self.output_root, repo_root=Path.cwd(), logger=self.logger, kg_service=kg_service,
            retention=(artifacts or {}).get('retention', 'compact'))
        self._partial = {}

    @contextmanager
    def _case_logging(self):
        self.output_root.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(self.output_root / 'run.log', encoding='utf-8')
        self.logger.addHandler(handler)
        try:yield
        finally:
            self.logger.removeHandler(handler)
            handler.close()

    def _version_guard(self, task, sources, resume, force_rebuild):
        marker = self.output_root / 'plan/state/planning_version.json'
        identity = {'version': PLANNING_VERSION, 'rtl_flow': task.rtl_flow,
                    'input_fingerprint': fingerprint({'task': dump(task), 'sources': sources.manifest,
                                                      'model': self.llm_client.executor.model,
                                                      'templates': self.llm_client.executor.templates})}
        if marker.exists():
            if json.loads(marker.read_text()) != identity:
                raise ValueError('Planning version/input/model changed; start a new output directory. No checkpoint conversion is allowed.')
            if force_rebuild:
                raise ValueError('force_rebuild cannot reset an existing compact sample or consumed budget; use a new directory')
            if not resume:
                raise ValueError('Existing compact output requires resume=True or a new directory')
        else:
            from zerorepo.rtl_impl.planning_version import require_case_version
            require_case_version(self.output_root)
        atomic_write_json(marker, identity)

    def run(self, task_input, resume=False, end_stage='stage1', force_rebuild=False, run_system_debug=True):
        task = PlannerTaskInput.model_validate(task_input)
        files = []
        for raw in task.spec_md_files:
            source = Path(raw).expanduser()
            files.extend(sorted(source.rglob('*.md')) if source.is_dir() else [source])
        if not files:raise ValueError('No Markdown specifications found')
        task = task.model_copy(update={'spec_md_files': list(dict.fromkeys(str(p.resolve()) for p in files)),
                                      'spec_images': [str(Path(p).expanduser().resolve()) for p in task.spec_images]})
        boundary_top = task.module_task_context.get('top_module')
        if task.rtl_flow == 'module' and not (boundary_top and task.module_task_context.get('target_interface')):
            raise ValueError('Module flow requires a frozen top_module and target_interface')
        if boundary_top:
            if task.required_top_module and task.required_top_module != boundary_top:
                raise ValueError('Required top differs from the frozen module boundary')
            task = task.model_copy(update={'required_top_module': boundary_top})
        if end_stage not in {f'stage{i}' for i in range(1, 7)}:raise ValueError('Unknown end_stage')
        sources = SourceIndex(self.output_root, task, chunk_chars=int(self.retrieval_limits.get('chunk_chars', 6000)))
        self._version_guard(task, sources, resume, force_rebuild)
        sources.freeze(task)
        self.llm_client.executor.begin_run(task, resume=resume)
        for agent in (self.stage1, self.stage2, self.stage3, self.stage4_module_plans, self.stage5, self.stage6):
            agent.compact_task = task
            agent.rtl_flow = task.rtl_flow
            # Compact boundary is passed once in each relevant context, not injected again by BaseStageAgent.
            agent.module_task_context = {}
        top = task.required_top_module or task.task_id
        boundary = {k: v for k, v in task.module_task_context.items() if k in {
            'top_module', 'target_interface', 'external_modules', 'dependency_interfaces', 'fixed_headers'}}
        self._partial = {'sources': sources, 'boundary': boundary, 'top': top,
                         'requirements': [], 'skeletons': {}, 'indices': {}, 'fragments': {},
                         'interfaces_for': {}, 'child_port_interfaces': {}}
        error_path = self.output_root / 'plan/state/module_environment_error.json'
        error_path.unlink(missing_ok=True)
        with self._case_logging():
            try:
                if self.planning_graph_writer:
                    self.planning_graph_writer.begin_run()
                    try:
                        self.kg_service.query('MATCH (m:Module {repo_uid:$repo_uid}) RETURN count(m) AS count',
                                              {'repo_uid': self.kg_service.repo_uid}, limit=1)
                    except Exception as exc:
                        if getattr(self.kg_service, 'mode', 'required') == 'required':
                            raise PlanningEnvironmentError(f'Required planning KG preflight failed: {exc}') from exc
                        self.logger.warning('Optional planning KG preflight failed: %s', exc)
                return self._run(task, end_stage, run_system_debug)
            except PlanningEnvironmentError as exc:
                atomic_write_json(error_path, {'status': 'tool_error', 'message': str(exc), 'version': PLANNING_VERSION})
                raise

    def _persist(self, relative, value):
        path = self.output_root / relative
        if relative.startswith('plan/stage') and path.exists():
            if json.loads(path.read_text()) != dump(value):
                raise ValueError(f'Planning artifact modified: {relative}; refusing to overwrite or regenerate')
            return
        atomic_write_json(path, dump(value))

    def _sync_kg(self, task):
        if self.planning_graph_writer:
            self.planning_graph_writer.sync_compact(task, self._partial['requirements'], self._partial['architecture'],
                self._partial['skeletons'], self._partial['indices'], self._partial['fragments'])

    def _run(self, task, end_stage, run_system_debug):
        p = self._partial
        self._stage_headers(task)
        from .agents.global_defines import read_global_defines_manifest
        headers = read_global_defines_manifest(self.output_root).get('global_define_files', [])
        if headers:p['boundary']['fixed_headers'] = [h['name'] for h in headers]
        p['compiler_include_dirs'] = [str(self.layout.rtl.resolve())]
        p['compiler_headers'] = [h['name'] for h in headers if h.get('must_include')]
        if task.rtl_flow == 'module':
            from .utils.compiler_check import check_compiler
            checked = check_compiler(p['boundary']['target_interface'],
                interfaces=p['boundary'].get('dependency_interfaces', {}),
                include_dirs=p['compiler_include_dirs'], headers=p['compiler_headers'],
                evidence_dir=self.output_root / 'plan/state/compiler/frozen_interface')
            if checked['status'] != 'pass':
                raise PlanningEnvironmentError('Frozen module interface/dependency is invalid; '
                    'no model correction requested: ' + '; '.join(checked.get('errors', [])))
        if p['boundary'].get('target_interface'):
            from zerorepo.rtl_impl.port_contracts import markdown_ports, ansi_module_ports, interface_contract_errors
            described = markdown_ports('\n'.join(p['sources'].documents.values()))
            diagnostics = interface_contract_errors(described, ansi_module_ports(p['boundary']['target_interface']),
                label='Markdown versus frozen interface') if described else []
            self._persist('plan/stage1/interface_diagnostics.json', diagnostics)
        p['requirements'] = self.stage1.run(task, p)
        p['top'] = task.required_top_module or self.stage1.detected_top or p['top']
        p['boundary']['top_module'] = p['top']
        self._persist('plan/stage1/target.json', {'top_module': p['top']})
        self._persist('plan/stage1/requirements.json', [dump(r) for r in p['requirements']])
        if end_stage == 'stage1':return p['requirements']
        decision = self.stage2.run(task, p)
        p['architecture'] = decision['selected']
        p['responsibilities'] = decision.get('responsibilities', {})
        self._persist('plan/stage2/architecture.json', {k: dump(v) for k, v in decision.items()})
        order = order_graph({m.name: m.children for m in p['architecture'].modules})
        self._sync_kg(task)
        if end_stage == 'stage2':return decision
        registry = dict(p['boundary'].get('dependency_interfaces', {}))
        for name in order:
            module = next(m for m in p['architecture'].modules if m.name == name)
            p['child_interfaces'] = {child: registry[child] for child in module.children}
            p['interface'] = p['boundary'].get('target_interface', '') if name == p['top'] else ''
            p['skeletons'][name] = self.stage3.run_module(task, p, module)
            skeleton = p['skeletons'][name]
            registry[name] = skeleton.header + '\nendmodule\n'
            p['interfaces_for'][name] = {**p['child_interfaces'], **p['boundary'].get('dependency_interfaces', {})}
            self._persist(f'plan/stage3/modules/{name}/skeleton.json', skeleton)
            self._persist(f'plan/stage3/modules/{name}/signal_index.json', {
                'writers': {s: b.id for b in skeleton.blocks for s in b.writes},
                'readers': {s: [b.id for b in skeleton.blocks if s in b.reads]
                            for s in dict.fromkeys(s for b in skeleton.blocks for s in b.reads)}})
        self._persist('plan/stage3/interfaces.json', registry)
        self._sync_kg(task)
        if end_stage == 'stage3':return p['skeletons']
        for name in order:
            p['indices'][name] = self.stage4_module_plans.run_module(name, p['skeletons'][name])
            self._persist(f'plan/stage4/modules/{name}/tasks.json', p['indices'][name])
        self._persist('plan/stage4/module_plans.json', {'version': PLANNING_VERSION, 'module_order': order,
            'module_plan_files': [{'module': n, 'plan_file': f'plan/stage4/modules/{n}/tasks.json'} for n in order]})
        self._persist('plan/stage4/planning_gate_report.json', {'version': PLANNING_VERSION, 'status': 'pass'})
        self._sync_kg(task)
        if end_stage == 'stage4':return p['indices']
        from zerorepo.experiments.module_context import external_interfaces
        from zerorepo.rtl_impl.port_contracts import ansi_module_ports
        p['child_port_interfaces'] = {name: [{'name': q.name, 'direction': q.direction, 'width': q.width}
            for q in ansi_module_ports(interface)] for name, interface in registry.items()}
        records = []
        for name in order:
            state = self.output_root / f'generate/state/assembled/{name}.json'
            rtl = self.layout.rtl / f'{name}.v'
            # Once assembled, RTL belongs to validation/debug. Never overwrite it
            # from pre-debug fragments on resume, even after an environment error.
            if state.exists():
                saved = json.loads(state.read_text())
                if saved['skeleton_fingerprint'] != fingerprint(dump(p['skeletons'][name])) or not rtl.is_file():
                    raise ValueError(f'Assembly checkpoint/input changed: {name}')
                # Restore original generation evidence for tools, without
                # assembling it over the RTL now owned by debug.
                for bid in p['indices'][name].block_ids:
                    fragment = self.output_root / f'generate/fragments/{name}/{bid}.v'
                    metadata = fragment.with_suffix('.json')
                    if fragment.is_file() and metadata.is_file():
                        entry = json.loads(metadata.read_text())
                        if fingerprint(fragment.read_text()) != entry['code_fingerprint']:
                            raise ValueError(f'Fragment evidence modified: {fragment}')
                        p['fragments'].setdefault(name, {})[bid] = {'path': str(fragment),
                            'code_fingerprint': entry['code_fingerprint'], 'observed': entry['observed']}
            else:
                p['fragments'][name] = self.stage5.run_module(task, p, name)
                self._sync_kg(task)
                if end_stage == 'stage5':continue
                code, issues, report = self.stage6.run_module(name, p['skeletons'][name], p['fragments'][name], p['indices'][name],
                    interfaces=p['interfaces_for'][name], child_interfaces=p['child_port_interfaces'],
                    include_dirs=p['compiler_include_dirs'], headers=p['compiler_headers'],
                    evidence_dir=self.output_root / f'generate/metadata/compiler/{name}/assembly')
                from .agents.global_defines import ensure_header_prefix
                code = ensure_header_prefix(code, p['compiler_headers'])
                atomic_write_text(rtl, code)
                self._persist(f'generate/metadata/static/{name}.json', {'issues': issues, 'observed': dump(report)})
                self._persist(f'generate/state/assembled/{name}.json', {'version': PLANNING_VERSION,
                    'skeleton_fingerprint': fingerprint(dump(p['skeletons'][name])), 'first_candidate': fingerprint(code)})
            records.append(ModuleResult(module=name, fragment_file=str(rtl), merged_file=str(rtl)))
            self._refresh_code_kg(rtl)
        self._sync_kg(task)
        if end_stage == 'stage5':return p['fragments']
        result = PipelineResult(task_id=task.task_id, module_order=order, module_files=records)
        result_path = self.layout.artifact('stage6_merge.json')
        if result_path.exists():
            saved = PipelineResult.model_validate_json(result_path.read_text())
            if saved.system_debug and saved.system_debug.get('status') in {'pass', 'fixed', 'fail'}:
                for record in records:
                    if saved.rtl_fingerprints.get(record.module) != fingerprint(Path(record.merged_file).read_text()):
                        raise ValueError('Finished RTL changed; refusing to rewrite or rerun the sample')
                return saved
        self._persist('generate/metadata/stage6_merge.json', result)
        if run_system_debug:
            from .agents.global_defines import read_global_defines_manifest
            debug_config = self.system_debug_runner.config
            if task.module_task_context:
                self.system_debug_runner.config = replace(debug_config, max_trials=min(15, debug_config.max_trials))
            try:
                debug = self.system_debug_runner.run_system(top_module=p['top'], task=task,
                    spec_text='\n\n'.join(p['sources'].documents.values()),
                    contract_json=json_text({'requirements': [dump(r) for r in p['requirements']],
                                             'fixed_boundary': p['boundary']}), merged_records=records)
            except Exception as exc:
                raise PlanningEnvironmentError(f'Unified verification/debug interrupted: {exc}') from exc
            result.system_debug = asdict(debug)
            result.latest_system_debug = asdict(debug)
            result.rtl_fingerprints = {r.module: fingerprint(Path(r.merged_file).read_text()) for r in records}
            self._persist('generate/metadata/stage6_merge.json', result)
            self._persist('debug/system_debug_latest.json', asdict(debug))
            if debug.status == 'error':
                raise PlanningEnvironmentError('Unified verification/debug interrupted: ' + debug.reason)
            for record in records:self._refresh_code_kg(Path(record.merged_file))
        return result

    def _stage_headers(self, task):
        from .agents.global_defines import copy_e203_canonical_define_files, copy_official_define_file
        if not task.module_task_context:
            copy_e203_canonical_define_files(top_module=self._partial['top'], oracle_root=self.debug_config.oracle_root,
                                           workspace_root=self.output_root, output_root=self.output_root)
            if self._partial['top'].startswith(('sdc', 'sd_')):
                copy_official_define_file(task=task, module_name='sd_defines', workspace_root=self.output_root,
                                         output_root=self.output_root)

    def _refresh_code_kg(self, rtl):
        if not self.planning_graph_writer:return
        try:self.kg_service.refresh_repo_files(changed_paths=[str(rtl)], stage='post_codegen', filter_to_planned_skeleton=False)
        except Exception as exc:
            if getattr(self.kg_service, 'mode', 'required') == 'required':
                raise PlanningEnvironmentError(f'Required generated-code KG update failed: {exc}') from exc
            self.logger.warning('Optional generated-code KG unavailable: %s', exc)

    def _fragment_completed(self, module, bid, fragment):
        self._partial['fragments'].setdefault(module, {})[bid] = fragment
        if self.planning_graph_writer:
            self.planning_graph_writer.upsert_fragment(module, bid, fragment)

    def _tool(self, call):
        p = self._partial
        if call['tool'] == 'read_spec':
            refs = call.get('ids', [])
            if len(refs) > int(self.retrieval_limits.get('max_chunks', 24)):
                return {'error': 'Request fewer source sections per tool call'}
            if not refs:
                return {'sources': [{'id': sid, 'title': text.strip().split('\n')[0][:120]}
                                    for sid, text in p['sources'].read(p['sources'].sections).items()],
                        'images': [i['id'] for i in p['sources'].manifest['images']]}
            return {**p['sources'].read(refs), '_images': p['sources'].image_paths(refs)}
        if call['tool'] == 'read_header':
            name = call.get('name', '')
            if name not in p['boundary'].get('fixed_headers', []) or Path(name).name != name:
                return {'error': 'Not a frozen public header'}
            path = self.layout.rtl / name
            return {'name': name, 'text': path.read_text()} if path.is_file() and not path.is_symlink() else {'error': 'Header unavailable'}
        name = call.get('module', '')
        if call['tool'] == 'query_rtl_kg':
            if not self.planning_context_retriever:return {'status': 'disabled'}
            try:return self.planning_context_retriever.get_module_context(name)
            except Exception as exc:
                if getattr(self.kg_service, 'mode', 'required') == 'required':
                    raise PlanningEnvironmentError(f'Required KG query failed: {exc}') from exc
                return {'status': 'unavailable', 'message': str(exc)}
        if call['tool'] == 'read_context':
            if name not in p['skeletons']:return {'error': 'No completed skeleton for this module'}
            skeleton = p['skeletons'][name]
            bid = call.get('block')
            if not bid:return {'header': skeleton.header, 'declarations': skeleton.declarations,
                               'blocks': [dump(b) for b in skeleton.blocks]}
            block = next((b for b in skeleton.blocks if b.id == bid), None)
            if block is None:return {'error': 'Unknown block'}
            path = self.output_root / f'generate/fragments/{name}/{bid}.v'
            return {'block': dump(block), 'code': path.read_text() if path.is_file() else ''}
        return {'error': 'Unknown read-only tool'}
