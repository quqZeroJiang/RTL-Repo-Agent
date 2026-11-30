"""Direct compact planning projection. No repository skeleton or obligation adapter."""
from pathlib import Path
import json
import logging

from zerorepo.rtl_impl.planning_version import PLANNING_VERSION, PlanningEnvironmentError
import hashlib

def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()

def atomic_write_json(path, value):
    from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json as write
    write(path, value)

PLANNING_SCHEMA_VERSION = PLANNING_VERSION


class PlanningGraphWriter:
    def __init__(self, kg_service, output_root, logger=None):
        self.kg_service = kg_service
        self.output_root = Path(output_root)
        self.logger = logger or logging.getLogger(__name__)
        self.projection_path = Path(kg_service.planning_projection_path)
        self._synced_fingerprint = None

    def begin_run(self):
        self._synced_fingerprint = None

    def sync_compact(self, task, requirements, architecture, skeletons, indices, fragments=None):
        repo = self.kg_service.repo_uid
        nodes, edges = [], []
        def add(kind, identity, **properties):
            uid = f'{repo}:{kind.lower()}:{identity}'
            nodes.append({'uid': uid, 'repo_uid': repo, 'kind': kind,
                          'planning_version': PLANNING_VERSION, **properties})
            return uid
        def edge(kind, source, target):
            uid = f'{source}:{kind}:{target}'
            edges.append({'uid': uid, 'eid': uid, 'type': kind, 'source_uid': source,
                          'target_uid': target, 'repo_uid': repo, 'planning_version': PLANNING_VERSION})
        reqs = {r.id: add('Requirement', r.id, name=r.id, text=r.text, source_refs=r.source_refs) for r in requirements}
        modules = {m.name: add('Module', m.name, name=m.name, role=m.goal, rtl_flow=task.rtl_flow,
                    planned_children=m.children,
                    planned_parents=[parent.name for parent in architecture.modules if m.name in parent.children])
                   for m in architecture.modules}
        for module in architecture.modules:
            mid = modules[module.name]
            for rid in module.requirement_refs:edge('SPECIFIES', reqs[rid], mid)
            for child in module.children:edge('DEPENDS_ON', mid, modules[child])
            skeleton = skeletons.get(module.name)
            if skeleton is None:continue
            signals = {}
            for b in skeleton.blocks:
                for name in b.reads + b.writes:
                    if name not in signals:
                        signals[name] = add('Signal', module.name + ':' + name, name=name, module=module.name)
                        edge('HAS_SIGNAL', mid, signals[name])
            bids = {b.id: add('FunctionalBlock', module.name + ':' + b.id, name=b.id, module=module.name,
                       block_kind=b.kind, goal=b.goal, clock_events=b.clock_events,
                       **self.fragment_properties((fragments or {}).get(module.name, {}).get(b.id, {})))
                    for b in skeleton.blocks}
            for b in skeleton.blocks:
                edge('HAS_BLOCK', mid, bids[b.id])
                for rid in b.requirement_refs:edge('IMPLEMENTS', bids[b.id], reqs[rid])
                for name in b.reads:edge('READS', bids[b.id], signals[name])
                for name in b.writes:edge('DRIVES', bids[b.id], signals[name])
                for child in b.depends_on:edge('DEPENDS_ON', bids[b.id], bids[child])
            boundary = task.module_task_context
            for name, interface in boundary.get('dependency_interfaces', {}).items():
                uid = add('DependencyInterface', name, name=name, interface=interface)
                edge('USES_INTERFACE', mid, uid)
        payload = {'schema_version': PLANNING_VERSION, 'repo_uid': repo, 'nodes': nodes, 'edges': edges}
        atomic_write_json(self.projection_path, payload)
        digest = fingerprint(payload)
        if digest == self._synced_fingerprint:return
        try:
            self.kg_service.upsert_planning_projection(nodes, edges)
            self._synced_fingerprint = digest
        except Exception as exc:
            if getattr(self.kg_service, 'mode', 'required') == 'required':
                raise PlanningEnvironmentError(f'Required planning KG update failed: {exc}') from exc
            self.logger.warning('Optional planning KG unavailable: %s', exc)

    @staticmethod
    def fragment_properties(fragment):
        if not fragment:return {}
        observed = fragment.get('observed', {})
        return {'fragment_path': str(fragment.get('path', '')), 'code_fingerprint': fragment.get('code_fingerprint', ''),
                'static_status': 'parsed', 'observed_reads': observed.get('reads', []),
                'observed_writes': observed.get('writes', []), 'local_declarations': observed.get('declarations', [])}

    def upsert_fragment(self, module, bid, fragment):
        projection = json.loads(self.projection_path.read_text())
        uid = f'{self.kg_service.repo_uid}:functionalblock:{module}:{bid}'
        node = next(n for n in projection['nodes'] if n['uid'] == uid)
        node.update(self.fragment_properties(fragment))
        atomic_write_json(self.projection_path, projection)
        self._synced_fingerprint = None  # The next module/stage sync reconciles optional failures.
        try:self.kg_service.upsert_planning_delta([node], [])
        except Exception as exc:
            if getattr(self.kg_service, 'mode', 'required') == 'required':
                raise PlanningEnvironmentError(f'Required fragment KG update failed: {exc}') from exc
            self.logger.warning('Optional fragment KG unavailable: %s', exc)


class PlanningContextRetriever:
    def __init__(self, kg_service, output_root=None, logger=None):
        self.kg_service, self.output_root = kg_service, Path(output_root) if output_root else None

    def get_module_context(self, module_name, require_spec=False, require_skeleton=False,
                           require_plan=False, include_code_interface=False, expected_fingerprints=None):
        result = self.kg_service.query(
            'MATCH (m:Module {repo_uid:$repo_uid, name:$module_name}) '
            'OPTIONAL MATCH (r:Requirement)-[:SPECIFIES]->(m) '
            'OPTIONAL MATCH (m)-[:HAS_BLOCK]->(b:FunctionalBlock) '
            'RETURN properties(m) AS module, collect(DISTINCT properties(r)) AS requirements, '
            'collect(DISTINCT properties(b)) AS blocks',
            {'repo_uid': self.kg_service.repo_uid, 'module_name': module_name}, limit=5)
        if not result.get('rows'):
            return {'status': 'not_yet_planned', 'module': {'name': module_name}, 'requirements': [], 'blocks': []}
        row = result['rows'][0]
        if self.output_root is None:return row
        def load(path):
            return json.loads(path.read_text()) if path.is_file() else {}
        skeleton = load(self.output_root / f'plan/stage3/modules/{module_name}/skeleton.json')
        plan = load(self.output_root / f'plan/stage4/modules/{module_name}/tasks.json')
        return {**row, 'specs': [{'fragment': {'id': r.get('name'), 'text': r['text'], 'source_refs': r['source_refs']}}
                               for r in row.get('requirements', []) if r and r.get('text')],
                'skeleton_artifact': skeleton, 'plan_artifact': plan}
