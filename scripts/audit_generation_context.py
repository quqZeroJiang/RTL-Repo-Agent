#!/usr/bin/env python3
"""Offline Stage5/6/storage/waveform comparisons; never calls a model or edits a case.

Stage5 compares reconstructed identical saved sections with no KG prompt on either
side. Stage6 compares composition-request input bodies, not the progressive agent's
whole conversation. Character/byte reductions are not billed-token estimates.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zerorepo.rtl_impl.compact_artifacts import canonical, pack_artifact, read_artifact, unpack_artifact
from zerorepo.rtl_impl.debug_agent.wave_view import summarize_wave
from zerorepo.rtl_impl.module_planner.agents.stage5_agent import Stage5Agent
from zerorepo.rtl_impl.module_planner.prompts.stage5_subtask_codegen import build_prompt
from zerorepo.rtl_impl.module_planner.schemas import ModulePlanArtifact, ModuleSkeletonExport
from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import ModuleContractBundle
from zerorepo.rtl_impl.module_planner.utils.generation_contracts import compose
from zerorepo.rtl_impl.module_planner.utils.local_repair import fingerprint
from zerorepo.rtl_impl.module_planner.utils.prompt_context import share_repair_context
from zerorepo.rtl_impl.module_planner.utils.skeleton_json import render_skeleton
from zerorepo.rtl_impl.module_planner.utils.stage5_sources import task_binding_view, task_prompt_context


def delta(before, after, **extra):
    return {"before": before, "after": after, "reduction_percent": round(100 * (1 - after / before), 2) if before else 0, **extra}


def audit(case):
    case = Path(case).resolve()
    touched = {}
    def read(path):
        path = Path(path)
        touched[path] = hashlib.sha256(path.read_bytes()).hexdigest()
        return read_artifact(path)
    records = {"storage": [], "skeleton_views": [], "stage5": [], "stage6_composition": [], "waveforms": []}
    artifact_paths = set()
    for pattern in ('plan/stage2/*.json', 'plan/stage3/modules/*/*.json', 'plan/stage4/modules/*/*.json',
                    'plan/stage4/spec_blocks.json', 'generate/metadata/contracts/*.json',
                    'generate/state/expected_contracts/*.json', 'generate/state/checkpoints/*.json'):
        artifact_paths.update(case.glob(pattern))
    for path in sorted(artifact_paths):
        logical = read(path)
        packed = pack_artifact(logical)
        assert unpack_artifact(packed) == logical
        assert fingerprint(unpack_artifact(packed)) == fingerprint(logical)
        before = len(path.read_bytes())
        normalized = len(canonical(logical).encode())
        encoded = len((canonical(packed) + '\n').encode())
        after = encoded if len(canonical(packed)) < len(canonical(logical)) else before
        records['storage'].append(delta(before, after, path=str(path.relative_to(case)),
            logical_bytes=normalized, shared_bytes=encoded, logical_roundtrip=True))
    for path in sorted(case.glob('plan/stage3/modules/*/skeleton.json')):
        export = ModuleSkeletonExport.model_validate(read(path))
        old, new = render_skeleton(export), render_skeleton(export, compact=True)
        records['skeleton_views'].append(delta(len(old), len(new), module=export.module))
    helper = Stage5Agent.__new__(Stage5Agent)
    for path in sorted(case.glob('generate/state/checkpoints/*.json')):
        checkpoint = read(path)
        module = checkpoint['module']
        bundle = ModuleContractBundle.model_validate(read(case / f'generate/state/expected_contracts/{module}.json'))
        plan = ModulePlanArtifact.model_validate(read(case / f'plan/stage4/modules/{module}/plan.json'))
        for entry in checkpoint.get('subtasks', []):
            source = entry.get('source_snapshot')
            if not source:
                continue
            task = deepcopy(source['subtask'])
            task.pop('timing_obligation_ids', None); task.pop('logical_value_tags', None)
            current = next(t for t in plan.subtasks if t.id == entry['subtask_id'])
            expected = next(t for t in bundle.tasks if t.task_id == current.id)
            previous = source['previous_snippets']
            if bundle.refinement_status == 'complete':
                required = set(current.depends_on_task_ids)
                required.update(s.driver_owner for s in bundle.symbols if current.id in s.consumers)
                required.update(s.declaration_owner for s in bundle.symbols if current.id in s.consumers or s.driver_owner == current.id)
                by_id = {t.id: t for t in plan.subtasks}
                pending = list(required)
                while pending:
                    for dep in getattr(by_id.get(pending.pop()), 'depends_on_task_ids', []):
                        if dep not in required:
                            required.add(dep); pending.append(dep)
                sections = helper._fragment_sections(previous) if previous else {}
                previous = '\n'.join(previous[v[0]:v[1]] for k, v in sections.items() if k in required)
            selected = source['spec_blocks']
            interfaces = source['interface_blocks']
            args = dict(task_id=source['task_id'], module_name=module, module_skeleton=source['skeleton'],
                selected_spec_blocks=json.dumps(selected, ensure_ascii=False, separators=(',', ':')),
                module_interface_spec_blocks=json.dumps(interfaces, ensure_ascii=False, separators=(',', ':')),
                previous_module_snippets=previous, global_defines_context=source['global_defines'])
            old = build_prompt(current_subtask=json.dumps(task_prompt_context(task), ensure_ascii=False, separators=(',', ':')), **args)
            old += '\n[EXPECTED_CONTRACT]\n' + json.dumps(expected.model_dump(), ensure_ascii=False)
            old += '\n[SHARED_SYMBOL_BINDINGS]\n' + json.dumps([s.model_dump() for s in bundle.symbols], ensure_ascii=False)
            fixed = [c.model_dump() for c in bundle.connections if c.task_id == current.id]
            if expected.process_kind == 'instance' or fixed:
                old += '\n[CHILD_INTERFACES]\n' + json.dumps({c['module']: c['ports'] for c in bundle.child_interfaces}, ensure_ascii=False)
            if fixed:
                old += '\n[FIXED_CHILD_CONNECTIONS]\n' + json.dumps(fixed, ensure_ascii=False)
            bindings, children = task_binding_view(bundle, current.id, child_interfaces=source['child_interfaces'])
            extra = {'EXPECTED_CONTRACT': expected.model_dump(), 'SHARED_SYMBOL_BINDINGS': bindings}
            if expected.process_kind == 'instance' or fixed:
                extra['CHILD_INTERFACES'] = children
            if fixed:
                extra['FIXED_CHILD_CONNECTIONS'] = fixed
            new = build_prompt(current_subtask=json.dumps(task, ensure_ascii=False, separators=(',', ':')), contract_inputs=extra, **args)
            records['stage5'].append(delta(len(old), len(new), module=module, task=current.id))
        sidecar = read(case / f'generate/metadata/contracts/{module}.json')
        fragment_path = case / f'generate/fragments/{module}_fragments.v'
        touched[fragment_path] = hashlib.sha256(fragment_path.read_bytes()).hexdigest()
        fragments = fragment_path.read_text()
        program = compose(bundle, sidecar.get('contracts', []), fragments)
        inputs = {'program_plan': program.model_dump(), 'expected': bundle.model_dump(), 'fragments': fragments}
        records['stage6_composition'].append(delta(len(canonical(inputs)), len(canonical(share_repair_context(inputs))), module=module))
    seen = set()
    for path in sorted(case.glob('debug/**/observations_*.json')):
        ledger = read(path)
        for observation in ledger.get('observations', {}).values():
            identity = observation['observation_id']
            if identity in seen:
                continue
            seen.add(identity)
            raw = observation['result']
            if raw.get('status') != 'ok' or not raw.get('rows'):
                continue
            old = {**raw, 'observation_id': identity, 'evidence_revision': ledger['revision'],
                   'request': observation['request'], 'cache_hit': False,
                   'hypothesis_linked': False, 'purpose': '', 'detail': 'auto'}
            new = summarize_wave(old)
            records['waveforms'].append(delta(len(canonical(old)), len(canonical(new)), observation_id=identity,
                source_rows=len(raw['rows']), shown_rows=len(new['rows'])))
    historical = {}
    usage_path = case / 'plan/state/request_usage.jsonl'
    if usage_path.is_file():
        touched[usage_path] = hashlib.sha256(usage_path.read_bytes()).hexdigest()
        attempts = [json.loads(line) for line in usage_path.read_text().splitlines() if line.strip()]
        run_ids = [r.get('run_id') for r in attempts if r.get('run_id')]
        latest_run = run_ids[-1] if run_ids else None
        attempts = list({(r.get('request_id'), r.get('transport_attempt')): r for r in attempts}.values())
        for row in attempts:
            if row.get('run_id') != latest_run or row.get('transport_attempt', 0) <= 0:
                continue
            stage = row.get('stage', '')
            if stage.startswith('stage5_refine_task_'):
                stage = 'stage5_refine_task'
            if not stage.startswith(('stage5', 'stage6')):
                continue
            total = historical.setdefault(stage, {'api_attempts': 0, 'input_tokens': 0, 'output_tokens': 0,
                'cache_read_input_tokens': 0, 'reasoning_tokens': 0, 'unknown_usage_attempts': 0,
                'unknown_cached_usage_attempts': 0, 'unknown_reasoning_usage_attempts': 0})
            total['api_attempts'] += 1
            usage = row.get('usage') or {}
            if not usage:
                total['unknown_usage_attempts'] += 1
            total['unknown_cached_usage_attempts'] += usage.get('cache_read_input_tokens') is None
            total['unknown_reasoning_usage_attempts'] += usage.get('reasoning_tokens') is None
            for field in ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'reasoning_tokens'):
                total[field] += usage.get(field) or 0
    historical_turns = {}
    for path in sorted(case.glob('generate/state/contract_turns/*/*/*.json')):
        if path.name.endswith('.pending.json') and path.with_name(path.name.replace('.pending.json', '.json')).exists():
            continue  # A terminal ledger already owns these event identities.
        data = read(path)
        for event in data.get('events', []):
            if event.get('error'):
                stage = path.parent.parent.name
                if stage.startswith('stage5_refine_task_'):
                    stage = 'stage5_refine_task'
                reason = event['error']
                # Keep diagnostics concise; never copy rejected model bodies.
                category = ('fixed_evidence_copy' if 'preserve program-derived evidence' in reason else
                            'other_validation' if 'ValueError' in reason or 'ValidationError' in reason else 'request_or_payload')
                historical_turns.setdefault(stage, Counter())[category] += 1
    totals = {group: delta(sum(r['before'] for r in rows), sum(r['after'] for r in rows), samples=len(rows))
              for group, rows in records.items()}
    changed = [str(p) for p, expected in touched.items() if hashlib.sha256(p.read_bytes()).hexdigest() != expected]
    if changed:
        raise ValueError(f'Input files changed during audit: {changed}')
    return {'case': str(case), 'mode': 'offline_no_model_calls', 'source_files_unchanged': len(touched),
        'units': {'storage': 'UTF-8 bytes', 'other_groups': 'characters'}, 'totals': totals, 'records': records,
        'historical_latest_recorded_usage': historical, 'historical_saved_turn_errors': historical_turns,
        'limitations': ['Stage5 reconstructs accepted task snapshots with KG omitted on both sides; retries/rejected calls are not reconstructed.',
            'Stage6 measures composition input bodies only, not the full semantic-merge conversation.',
            'Waveforms measure all unique stored query results, including short results where summaries can be larger.',
            'These are not token, price, generation-quality or retry-count improvement measurements.']}


def markdown(report):
    labels = {'storage': '机器产物（UTF-8 字节）', 'skeleton_views': '骨架阅读文档（字符）',
              'stage5': 'Stage5 重建请求（字符）', 'stage6_composition': 'Stage6 组合输入正文（字符）',
              'waveforms': '波形查询返回（字符）'}
    lines = ['# RTL 上下文精简离线对比', '', f"输入：`{Path(report['case']).name}`。未调用模型；核对 {report['source_files_unchanged']} 个输入文件，内容均未变化。", '',
             '| 对比项 | 样本 | 原长度 | 新长度 | 减少 |', '|---|---:|---:|---:|---:|']
    for group, row in report['totals'].items():
        lines.append(f"| {labels[group]} | {row['samples']} | {row['before']:,} | {row['after']:,} | {row['reduction_percent']}% |")
    lines += ['', '机器产物逐个通过逻辑对象与指纹等价检查。活动 checkpoint 的指针收益未计入上表，表中仅计文件内无损共享。', '',
        'Stage5 使用保存的已接受任务快照、合同和依赖片段重建，双方均不含 KG 提示词；不含历史重试和拒绝的请求，也不是历史请求逐字重放。Stage6 只比较组合计划输入正文，不代表完整合并会话。', '',
        '波形覆盖所有保存的唯一查询，包括摘要比原文更长的短查询。摘要最多展示 12 行；完整查询行仍可分页读取。', '',
        '字符数和磁盘字节数不等于 token 或费用。实际模型质量、重试次数和付费收益须通过后续真实生成比较；本次没有执行付费全流程。', '']
    if report['historical_latest_recorded_usage']:
        lines += ['', '## 历史用量（原运行记录，非优化后实测）', '',
            '| 阶段 | API 次数 | 输入 tokens | 输出 tokens | reasoning tokens |', '|---|---:|---:|---:|---:|']
        for stage, row in report['historical_latest_recorded_usage'].items():
            lines.append(f"| {stage} | {row['api_attempts']} | {row['input_tokens']:,} | {row['output_tokens']:,} | {row['reasoning_tokens']:,} |")
        lines += ['', 'reasoning tokens 是输出用量中的子集，不能与输出量重复相加。旧记录未覆盖的 Stage6 检索和语义合并调用不补估为零。新实现为这些路径接入统一计量；错误分类详情见 JSON 报告。', '']
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case', type=Path)
    parser.add_argument('--json-output', type=Path)
    parser.add_argument('--markdown-output', type=Path)
    args = parser.parse_args()
    for output in (args.json_output, args.markdown_output):
        if output and output.resolve().is_relative_to(args.case.resolve()):
            parser.error('Reports must be outside the source case')
    report = audit(args.case)
    if args.json_output:
        args.json_output.parent.mkdir(parents=True, exist_ok=True)
        args.json_output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    if args.markdown_output:
        args.markdown_output.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_output.write_text(markdown(report))
    print(json.dumps(report['totals'], ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
