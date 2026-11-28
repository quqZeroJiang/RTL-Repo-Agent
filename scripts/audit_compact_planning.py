#!/usr/bin/env python3
"""Read-only offline projection of saved design decisions into compact planning.

This measures structure/context, not model quality, paid tokens, or future bills.
No model/client is constructed. Historical runtime artifacts are never rewritten.
"""
from __future__ import annotations
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zerorepo.rtl_impl.compact_artifacts import read_artifact
from zerorepo.rtl_impl.module_planner.schemas.compact import (
    PLANNING_VERSION, Requirement, Requirements, Candidates, Skeleton, Block, Module, Architecture, TaskIndex)
from zerorepo.rtl_impl.module_planner.schemas.common import PlannerTaskInput
from zerorepo.rtl_impl.module_planner.utils.compact_planning import SourceIndex, dump


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=dump)


def chars(value):return len(encode(value))


def non_rtl(value):
    if isinstance(value, dict):
        return {k: non_rtl(v) for k, v in value.items() if k not in {
            'code', 'header', 'declarations', 'module_frame', 'code_shape', 'module_interface_code'}}
    if isinstance(value, list):return [non_rtl(v) for v in value]
    return value


def delta(before, after):
    return {'before_chars': before, 'after_chars': after,
            'reduction_percent': round(100 * (1 - after / before), 2) if before else None}


def audit_case(root):
    root = root.resolve()
    touched = {}
    def read(path):
        touched[path] = hashlib.sha256(path.read_bytes()).hexdigest()
        return read_artifact(path)
    stage1 = read(root / 'plan/stage1/contracts.json')
    stage2 = read(root / 'plan/stage2/stage2_decomposition.json')
    paths = stage1.get('fact_ledger', {}).get('source_files', [])
    paths = [str(p) for p in paths if isinstance(p, str) and Path(p).is_file()]
    if not paths:
        paths = list(dict.fromkeys(ref['source_file'] for r in stage2['responsibilities']
                    for ref in r.get('source_refs', []) if Path(ref['source_file']).is_file()))
    if not paths:raise ValueError(f'No available original specifications: {root}')
    task = PlannerTaskInput(task_id=stage1['task_id'], spec_md_files=paths)
    sources = SourceIndex(root, task)  # In-memory only; deliberately do not freeze/write.
    requirements = []
    coarse_source_refs = 0
    for r in stage2['responsibilities']:
        refs = []
        for old in r.get('source_refs', []):
            for doc in sources.manifest['documents']:
                if str(Path(old['source_file']).resolve()) != doc['original_path']:continue
                quote = old.get('quote', '')
                offset = sources.documents[doc['id']].find(quote) if quote else -1
                if offset < 0:
                    coarse_source_refs += 1
                    refs.extend(sid for sid, loc in sources.sections.items() if loc['document'] == doc['id'])
                    continue
                for sid, location in sources.sections.items():
                    if location['document'] == doc['id'] and location['start'] <= max(offset, 0) < location['end']:
                        refs.append(sid);break
        requirements.append(Requirement(id=r['responsibility_id'], text=r['description'],
                                       source_refs=list(dict.fromkeys(refs)) or list(sources.sections)))
    compact_candidates = {}
    for old in stage2['candidates']:
        children = {}
        for e in old.get('hierarchy', old.get('hierarchy_edges', [])):
            children.setdefault(e.get('parent'), []).append(e.get('child'))
        compact_candidates[old['candidate_id']] = Architecture(modules=[Module(
            name=m['module'], goal=m.get('role', ''), requirement_refs=m.get('responsibility_ids', []),
            children=children.get(m['module'], [])) for m in old['modules']])
    selected = stage2.get('selected_candidate_id')
    compact_architecture = {k: dump(v) for k, v in compact_candidates.items()}
    old_skeletons, skeletons, indices, task_rows, stage5_rows = [], {}, {}, [], []
    for path in sorted(root.glob('plan/stage3/modules/*/skeleton.json')):
        old = read(path);old_skeletons.append(old)
        plan_path = root / f'plan/stage4/modules/{path.parent.name}/plan.json'
        if not plan_path.exists():continue
        plan = read(plan_path)
        blocks = []
        for b in old.get('structural_blocks', []):
            if b.get('block_kind') in {'decl', 'declaration'}:continue
            boundary = b.get('fragment_contract', {})
            def names(key):return [s for s in boundary.get(key, []) if re.fullmatch(r'[A-Za-z_][\w$]*', s)]
            block = Block(id=b['block_id'], kind='sequential' if boundary.get('clock_events') else 'combinational',
                goal=b.get('purpose', ''), reads=names('requires'), writes=names('owns'),
                clock_events=boundary.get('clock_events', []))
            matching = [t for t in plan['subtasks'] if b['block_id'] in t.get('target', '') or b['block_id'] == t['id']]
            block.requirement_refs = list(dict.fromkeys(r for t in matching for r in t.get('responsibility_ids', [])))
            blocks.append(block)
        skeleton = {'blocks': [dump(b) for b in blocks]}
        skeletons[path.parent.name] = skeleton
        index = TaskIndex(module=path.parent.name, block_ids=[b.id for b in blocks])
        indices[path.parent.name] = dump(index)
        task_rows.append(delta(chars(plan), chars(index)))
        for b in blocks:
            refs = b.requirement_refs or [r.id for r in requirements]
            new_context = {'block': dump(b), **sources.relevant(requirements, refs),
                           'direct_dependencies': {}}
            stage5_rows.append({'module': path.parent.name, 'block': b.id,
                                'new_non_rtl_input_chars': chars(new_context)})
    drafts = [dict(text=r.text, source_refs=r.source_refs) for r in requirements]
    compact_output = chars({'requirements': drafts}) + chars(compact_architecture) + chars(skeletons)
    old_model_outputs = []
    for path in sorted(root.glob('plan/state/execution/*.json')):
        node = read(path)
        if not node.get('stage', '').startswith(('stage1', 'stage2', 'stage3')):continue
        raw = node.get('last_response') or node.get('candidate')
        if isinstance(raw, str):
            try:raw = json.loads(raw)
            except ValueError:continue
        if raw:old_model_outputs.append(non_rtl(raw))
    original_artifacts = chars(stage1) + chars(stage2) + sum(chars(non_rtl(s)) for s in old_skeletons)
    artifact_projection = delta(original_artifacts, compact_output)
    compact_input_replay = []
    # Stage1 prompt includes complete originals once, not path/hash/evidence copies.
    compact_input_replay.append(chars({'original': sources.read(sources.sections), 'schema': Requirements.model_json_schema()}))
    shared = {'requirements': [dump(r) for r in requirements]}
    compact_input_replay.append(chars({**shared, 'schema': Candidates.model_json_schema()}))
    for _ in range(2):compact_input_replay.append(chars({**shared, 'candidates': compact_architecture}))
    for name, skeleton in skeletons.items():
        req_ids = list(dict.fromkeys(r for b in skeleton['blocks'] for r in b['requirement_refs']))
        compact_input_replay.append(chars({**sources.relevant(requirements, req_ids or [r.id for r in requirements]),
                                          'module': name, 'schema': Skeleton.model_json_schema()}))
    metrics_path = root / 'plan/metrics.json'
    metrics = read(metrics_path) if metrics_path.exists() else {}
    # A one-block correction carries one entity, relevant original sections and
    # immediate dependencies. This is a serialized request-body proxy.
    block = next((b for s in skeletons.values() for b in s['blocks']), {})
    repair_refs = block.get('requirement_refs') or [r.id for r in requirements[:1]]
    local_repair = {'entities': [{'path': ['blocks', 0], 'value': block}],
                    'context': sources.relevant(requirements, repair_refs)}
    for path, sha in touched.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sha, f'Historical artifact changed: {path}'
    return {'case': root.name if root.name != 'workspace' else str(root.parents[3].name) + '/' + root.parents[2].name,
        'root': str(root), 'schema_version': PLANNING_VERSION,
        'canonical_non_rtl_artifact_projection': artifact_projection,
        'saved_last_model_output_vs_projection': delta(sum(chars(d) for d in old_model_outputs), compact_output),
        'stage4_task_files': {'comparison': delta(sum(r['before_chars'] for r in task_rows), sum(r['after_chars'] for r in task_rows)),
                              'model_calls_in_new_pipeline': 0},
        'new_context_body_replay_chars': sum(compact_input_replay),
        'new_stage5_contexts': stage5_rows, 'one_block_correction_body_chars': chars(local_repair),
        'historical_actual_usage': metrics or None,
        'projection_limitations': 'Same saved descriptions/goals, programmatic structural projection, no new model outputs. '
            'Original RTL tables/specifications retained. Unrecoverable old fragment boundaries are not inferred. '
            'Unlocatable old quotes conservatively select the whole available source document, never a fabricated exact source. '
            'Historical node outputs retain only their last response, not all failed replies. '
            'Context replay excludes system prompts, RTL headers/code and tool-selected additions; it is not provider usage.',
        'coarse_document_source_fallbacks': coarse_source_refs,
        'historical_files_sha256': {str(p): sha for p, sha in touched.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cases', nargs='*', type=Path)
    parser.add_argument('--output', type=Path, default=Path('docs/compact-planning-cost-audit.json'))
    args = parser.parse_args()
    roots = args.cases or [Path('rtl_outputs/_acceptance/api_validation_20261107/aes_inv_cipher_system_hard'),
        Path('rtl_outputs/e203_ifu_system'), Path('rtl_outputs/_acceptance/api_validation_20261107/e203_exu_alu_system'),
        Path('rtl_experiments/deepseek-v4-pro/zerorepo/20261121T045706Z_37114fc1/aes_sbox/run_001/attempt_001/workspace'),
        Path('rtl_experiments/deepseek-v4-pro/zerorepo/20261121T045706Z_37114fc1/aes_key_expand_128/run_005/attempt_001/workspace')]
    if any(args.output.resolve().is_relative_to(p.resolve()) for p in roots):parser.error('Output must be outside historical cases')
    rows = [audit_case(p) for p in roots]
    report = {'kind': 'offline_native_schema_projection', 'paid_api_calls': 0, 'planning_version': PLANNING_VERSION,
              'actual_new_usage': None, 'actual_bill_reduction': None, 'cases': rows,
              'aggregate_saved_last_model_outputs_vs_projection': delta(
                  sum(r['saved_last_model_output_vs_projection']['before_chars'] for r in rows),
                  sum(r['saved_last_model_output_vs_projection']['after_chars'] for r in rows)),
              'aggregate_non_rtl_artifacts': delta(sum(r['canonical_non_rtl_artifact_projection']['before_chars'] for r in rows),
                                                   sum(r['canonical_non_rtl_artifact_projection']['after_chars'] for r in rows)),
              'macro_case': {'task': 'e203_exu_alu_rglr', 'historical_module_planning_baseline': None,
                             'note': 'No comparable historical module run found; resource/boundary and fixed-RTL injection validation are reported separately. No invented baseline.'}}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    for row in rows:print(row['case'], row['canonical_non_rtl_artifact_projection'], row['stage4_task_files']['comparison'])
    print('aggregate:', report['aggregate_non_rtl_artifacts'])
    return 0


if __name__ == '__main__':raise SystemExit(main())
