#!/usr/bin/env python3
"""Replay historical refinement failures or run isolated Stage5/6 acceptance.

Uses existing verified planning JSON. Never invokes Stage1--4 models or system debug.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
from pathlib import Path
import shutil
import sys
import time

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zerorepo.rtl_impl.compact_artifacts import read_artifact
from zerorepo.rpg_gen.base.llm_client import LLMConfig
from zerorepo.rtl_impl.module_planner import PlannerRunner
from zerorepo.rtl_impl.module_planner.module_organizer import build_stage2_planning_input
from zerorepo.rtl_impl.module_planner.schemas import (
    ModuleOrganizationArtifact, ModulePlanArtifact, PlannerTaskInput, Stage1ContractsArtifact,
    Stage2DecompositionArtifact, Stage2RepoSkeletonArtifact, Stage3ModuleSkeletonArtifact,
    Stage4ModulePlansArtifact, Stage4SpecBlocksArtifact, Stage5CodegenArtifact, Stage6MergeArtifact,
)
from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import RefinementWorkState, GenerationContractConfig
from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json
from zerorepo.rtl_impl.module_planner.utils.contract_refinement import consume_bindings, consume_relations, apply_bindings
from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl, overlaps, parse_contract_ast, descendants
from zerorepo.rtl_impl.module_planner.utils.contract_behavior import run_behavior_checks
from zerorepo.rtl_impl.module_planner.utils.generation_contracts import inherited_bundle, load_bundle, check_module, write_summary
from zerorepo.rtl_impl.module_planner.utils.local_repair import fingerprint, strict_json
from zerorepo.rtl_impl.module_planner.utils.responsibility_planning import planning_report


def load_case(root):
    def read(kind, path):
        return kind.model_validate(read_artifact(root / path))
    return {
        'stage1': read(Stage1ContractsArtifact, 'plan/stage1/contracts.json'),
        'stage2': read(Stage2RepoSkeletonArtifact, 'plan/stage2/repo_skeleton.json'),
        'stage2_decomposition': read(Stage2DecompositionArtifact, 'plan/stage2/stage2_decomposition.json'),
        'modules': read(ModuleOrganizationArtifact, 'plan/stage2/modules.json'),
        'stage3': read(Stage3ModuleSkeletonArtifact, 'plan/stage3/module_skeletons.json'),
        'stage4': read(Stage4ModulePlansArtifact, 'plan/stage4/module_plans.json'),
        'spec_blocks': read(Stage4SpecBlocksArtifact, 'plan/stage4/spec_blocks.json'),
    }


def replay(source, output):
    inputs = load_case(source)
    results = []
    for module in inputs['spec_blocks'].modules:
        plan = ModulePlanArtifact.model_validate(read_artifact(source / f'plan/stage4/modules/{module.module}/plan.json'))
        skeleton = read_artifact(source / f'plan/stage3/modules/{module.module}/skeleton.json')
        bundle = inherited_bundle(module.module, plan, skeleton, module.model_dump())
        state = RefinementWorkState(input_fingerprint=bundle.source_fingerprint)
        payloads = []
        for path in (source / 'generate/state/contract_turns/stage5_contract_refine' / module.module).glob('*.pending.json'):
            for event in read_artifact(path).get('events', []):
                try:
                    payloads.append(strict_json(event['response']))
                except (ValueError, KeyError):
                    pass
        accepted_counts = []
        relation_counts = []
        relation_states = {t.task_id: RefinementWorkState(input_fingerprint=t.task_id) for t in bundle.tasks}
        for payload in payloads:
            consume_bindings(payload, state, bundle)
            apply_bindings(bundle, state)
            for t in bundle.tasks:
                if t.obligation_ids:
                    consume_relations(payload, relation_states[t.task_id], bundle, t,
                        next(p for p in plan.subtasks if p.id == t.task_id), module.model_dump())
            accepted_counts.append(len(state.accepted.get('symbols', {})))
            relation_counts.append(sum(len(s.accepted.get('relations', {})) for s in relation_states.values()))
        results.append({'module': module.module, 'responses_replayed': len(payloads),
                        'accepted_bindings_by_response': accepted_counts, 'accepted_relations_by_response': relation_counts,
                        'issues': [i.model_dump() for i in state.issues],
                        'relation_issues': {k: [i.model_dump() for i in s.issues] for k, s in relation_states.items()}})
    atomic_write_json(output, {'mode': 'offline_replay', 'modules': results,
                              'claim': 'Legacy responses without exact evidence quotes remain unverified'})


def inject(root, module, obligation, passed_ids):
    """Alter a real RHS in a copied DUT; expected expressions remain frozen."""
    bundle = load_bundle(root / f'generate/state/expected_contracts/{module}.json')
    selected = [(t, r) for t in bundle.tasks for r in t.relations
                if r.obligation_id == obligation and r.id in passed_ids and r.kind != 'invariant']
    if not selected:
        return {'status': 'skipped', 'reason': 'No passing baseline relation'}
    # Prefer an explicit hold rule over a reset/load rule in a mixed obligation.
    holds = [(t,r) for t,r in selected if r.kind == 'state_update'
             and (r.guard in {"1'b0", '0'} or r.expression.strip()==r.target)]
    task, relation = (holds or selected)[0]
    code = (root / f'generate/rtl/{module}.v').read_text()
    observed = analyze_rtl(code, full_module=True)
    assignments = [a for a in observed.assignments if a.scope == 'module'
                   and any(overlaps(t, relation.target) for t in a.targets) and a.expression]
    if not assignments:
        return {'status': 'skipped', 'reason': 'No safely located RHS for injection'}
    lines = code.splitlines(keepends=True)
    edits = {}
    for assignment in assignments:
        start = sum(len(line) for line in lines[:assignment.line - 1])
        # Locate the RHS after an assignment operator, never a same-named LHS.
        pattern = r"(?:<=|(?<![=!<>])=(?!=))\s*(" + re.escape(assignment.expression) + r")"
        match = re.search(pattern, code[start:])
        if match:
            location = start + match.start(1)
            edits[location] = (assignment.expression, assignment.line)
    if not edits:
        return {'status': 'skipped', 'reason': 'RHS source mapping unavailable'}
    changed = code
    mutation_kind = 'rhs_inversion'
    if holds:
        # Insert a hold violation into the EXISTING sequential process; do not
        # create a second driver or damage unrelated reset/load assignments.
        from zerorepo.rtl_impl.debug_agent.trace_slicer import _get_ts_parser
        tree, offsets, _ = parse_contract_ast(_get_ts_parser(), code.encode())
        first_line = assignments[0].line
        processes = [n for n in descendants(tree.root_node) if n.type=='always_construct'
                     and n.start_point.row+1 <= first_line <= n.end_point.row+1]
        process = next(iter(processes), None)
        block = next((n for n in descendants(process) if n.type=='seq_block'), None) if process else None
        end = next((n for n in reversed(block.children) if n.type=='end'), None) if block else None
        if end is None:
            return {'status':'skipped','reason':'No safely located sequential block for hold injection'}
        position = offsets[end.start_byte] if offsets is not None else end.start_byte
        fault = f"\nif (({relation.applies_when}) && !({relation.guard})) {relation.target} <= ~({relation.target});\n"
        raw = code.encode()
        changed = (raw[:position]+fault.encode()+raw[position:]).decode()
        mutation_kind = 'hold_condition_violation'
    else:
        for location, (expression, _) in sorted(edits.items(), reverse=True):
            changed = changed[:location] + '~(' + expression + ')' + changed[location + len(expression):]
    probe = bundle.model_copy(deep=True)
    probe.tasks = [task.model_copy(deep=True)]
    probe.tasks[0].relations = [relation]
    directory = root / 'acceptance_mutations' / module / obligation
    items, errors = run_behavior_checks(probe, changed, directory, phase='acceptance_mutation',
        support_files=[str(p) for p in (root / 'generate/rtl').glob('*.v') if p.stem != module])
    result = {'status': 'detected' if any(i.status == 'fail' for i in items) else 'not_detected',
              'relation': relation.id, 'mutation_kind': mutation_kind,
              'changed_assignments': ([] if holds else [{'line': line, 'rhs': expr} for expr, line in edits.values()]),
              'items': [i.model_dump() for i in items], 'errors': errors}
    atomic_write_json(directory / 'mutation_report.json', result)
    return result


def evaluate(root, source, config=None):
    # Recheck actual delivered files before using evidence or injecting faults.
    # A checker-only upgrade needs no model calls or regeneration.
    layout = ArtifactLayout(root)
    generated = Stage6MergeArtifact.model_validate(read_artifact(layout.artifact('stage6_merge.json')))
    fragments = Stage5CodegenArtifact.model_validate(read_artifact(layout.artifact('stage5_codegen.json')))
    for record in generated.module_files:
        code = layout.rtl / f'{record.module}.v'
        if record.status == 'completed' and code.is_file():
            check_module(root, record.module, code.read_text(), phase='acceptance_final', config=config,
                support_files=[str(p) for p in layout.rtl.glob('*.v') if p.stem != record.module])
    summary = write_summary(root, generated.module_order, generation_records=generated.module_files,
                            fragment_records=fragments.module_files)
    targets = {
        'shiftrows': ('cipher_core', 'OB_SHIFTROWS_WIRING'),
        'addroundkey': ('cipher_core', 'OB_ADDROUNDKEY_XOR'),
        'key_load_mapping': ('key_schedule', 'OBL_KEY_WORD_LOAD'),
        'reset': ('key_schedule', 'OBL_KEY_WORD_RESET'),
        'hold': ('cipher_core', 'OB_TEXT_IN_REG'),
    }
    coverage = {}
    for name, (module, obligation) in targets.items():
        try:
            bundle = load_bundle(root / f'generate/state/expected_contracts/{module}.json')
            relations = [r for t in bundle.tasks for r in t.relations if r.obligation_id == obligation]
            report = read_artifact(root / f'generate/metadata/contract_checks/{module}.json')
            checks = [i for i in report['items'] if i['method'] == 'simulation' and i['obligation_id'] == obligation]
            mutation = inject(root, module, obligation, {i['id'] for i in checks if i['status'] == 'pass'})
            coverage[name] = {'relations': len(relations), 'checks': checks, 'mutation': mutation,
                              'executed': bool(relations) and {i['id'] for i in checks} == {r.id for r in relations}
                                          and all(i['status'] in {'pass', 'fail'} for i in checks)}
        except (OSError, ValueError, KeyError) as exc:
            coverage[name] = {'relations': 0, 'checks': [], 'executed': False,
                              'mutation': {'status': 'skipped', 'reason': f'Target unavailable: {exc}'}}
    old = read_artifact(source / 'generate/metadata/contract_summary.json')
    baseline_refinement = {}
    for module in generated.module_order:
        try:
            before = load_bundle(ArtifactLayout(source).generation_contract_bundle(module))
            refs = [r for t in before.tasks for r in t.relations]
            baseline_refinement[module] = {'status': before.refinement_status, 'tasks': len(before.tasks),
                'bound_tasks': sum(t.binding_complete for t in before.tasks), 'symbols': len(before.symbols),
                'relations': len(refs), 'obligations_with_relations': len({r.obligation_id for r in refs})}
        except (OSError, ValueError) as exc:
            baseline_refinement[module] = {'status': 'unavailable', 'reason': str(exc)}
    reviews = []
    review_path = root / 'expected_contract_review.json'
    if review_path.is_file():
        review_data = read_artifact(review_path)
        for review in review_data.get('reviews', [review_data]):
            current = load_bundle(layout.generation_contract_bundle(review['module']))
            live = layout.rtl / f"{review['module']}.v"
            if (review.get('contract_fingerprint') == current.contract_fingerprint
                    and (not review.get('code_fingerprint') or live.is_file()
                         and review['code_fingerprint'] == fingerprint(live.read_text()))):
                reviews.append(review)
    for name, target in coverage.items():
        target['expected_semantics_reviews'] = [r for r in reviews if name in r.get('target_names', [])]
    request_statistics = {}
    # This acceptance uses full retention. Read its own generation traces,
    # excluding historical Stage1--4 request records copied with planning.
    for stage in ('stage5_contract_repair', 'stage6_contract_repair'):
        statistics = {}
        for status_path in (root / 'generate/traces/requests' / stage).glob('*/*/status.json'):
            event = read_artifact(status_path)
            module = status_path.parent.parent.name
            stats = statistics.setdefault(module, {'requests': 0, 'transport_attempts': 0, 'statuses': {}})
            stats['requests'] += 1
            stats['transport_attempts'] += len(list(status_path.parent.glob('attempt_*.status.json')))
            status = event.get('status', 'unknown')
            stats['statuses'][status] = stats['statuses'].get(status, 0) + 1
        request_statistics[stage] = statistics
    return {'targets': coverage, 'baseline': old, 'baseline_refinement': baseline_refinement, 'current': summary,
            'expected_contract_reviews': reviews,
            'repair_request_statistics': request_statistics,
            'method_acceptance': 'passed' if all(c['executed'] and c['mutation']['status'] == 'detected'
                                                for c in coverage.values())
                and not any(r.get('verdict') == 'fail' for r in reviews) else 'failed'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path('rtl_outputs/aes_cipher_top'))
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--config', type=Path, default=Path('configs/zerorepo_config.yaml'))
    parser.add_argument('--replay-only', action='store_true')
    parser.add_argument('--evaluate-only', action='store_true', help='Recheck acceptance targets and copied mutations without model calls')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--retry-epoch', type=int, default=0)
    args = parser.parse_args()
    source, root = args.source.resolve(), args.root.resolve()
    if root == source or source in root.parents or root in source.parents:
        parser.error('Acceptance directory must be separate from the source case')
    root.mkdir(parents=True, exist_ok=True)
    if args.replay_only:
        replay(source, root / 'replay_report.json')
        print(json.dumps({'report': str(root / 'replay_report.json')}))
        return 0
    if args.evaluate_only:
        opts = yaml.safe_load(args.config.read_text()).get('rtl_module_planner', {})
        result = evaluate(root, source, GenerationContractConfig.model_validate(opts.get('generation_contracts', {})))
        atomic_write_json(root / 'acceptance_evaluation.json', result)
        print(json.dumps({'method_acceptance': result['method_acceptance'],
                          'report': str(root / 'acceptance_evaluation.json')}))
        return 0 if result['method_acceptance'] == 'passed' else 1
    if (root / 'generate').exists() and not args.resume:
        parser.error('Existing generation requires --resume or a new root')
    if not (root / 'plan').exists():
        shutil.copytree(source / 'plan', root / 'plan')
    original_hashes = {str(p.relative_to(source)): fingerprint(p.read_bytes().hex()) for p in source.rglob('*')
                       if p.is_file() and 'plan' in p.relative_to(source).parts[:1]}
    inputs = load_case(root)
    contracts = inputs['stage1']
    spec = Path(inputs['stage3'].module_records[0].source_refs.module_spec_file).resolve()
    task = PlannerTaskInput(task_id=contracts.task_id, spec_md_files=[str(spec)], project_type='light_repo_spec2rtl')
    inputs['stage2_input'] = build_stage2_planning_input(stage1_artifact=contracts, task_input=task)
    gate = planning_report(root, inputs['stage2_input'], inputs['stage2_decomposition'], inputs['stage2'],
                           inputs['modules'], inputs['stage3'], inputs['stage4'])
    if gate['status'] != 'passed':
        atomic_write_json(root / 'acceptance_report.json', {'status': 'blocked', 'gate': gate})
        return 1
    inputs['planning_gate_report'] = gate
    inputs['stage5_input_fingerprint'] = fingerprint({'gate': gate, 'acceptance_version': 1})
    cfg = yaml.safe_load(args.config.read_text())
    opts = cfg.get('rtl_module_planner', {})
    logger = logging.getLogger('generation-acceptance')
    logger.setLevel(logging.INFO)
    handler = logging.FileHandler(root / 'run.log', encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logger.addHandler(handler)
    runner = PlannerRunner(root, llm_config=LLMConfig.from_dict(cfg['llm']), logger=logger,
        request_policy=opts.get('request_policy'), execution_policy=opts.get('execution_policy'),
        artifacts={'retention': 'full'}, retrieval_limits=opts.get('retrieval_limits'),
        generation_contracts={**opts.get('generation_contracts', {}), 'refinement_retry_epoch': args.retry_epoch})
    runner._allow_debug_generation_reuse = False
    runner._current_planning_inputs = inputs
    runner._current_task = task
    runner.llm_client.executor.begin_run(task, resume=args.resume)
    runner.retention.initialize(task.task_id)
    start = time.monotonic()
    result = {'real_model': True, 'source': str(source), 'scope': 'stage5-stage6-module-syntax-contracts',
              'external_kg_used': False, 'system_debug_requested': False}
    try:
        runner._run_stage6_per_module(task, inputs, inputs['spec_blocks'], run_system_debug=False)
        result.update(evaluate(root, source, runner.stage5.contract_config), status='completed')
    except Exception as exc:
        logger.exception('Generation acceptance failed')
        result.update(status='blocked', error=f'{type(exc).__name__}: {exc}')
    result['elapsed_seconds'] = time.monotonic() - start
    result['original_planning_unchanged'] = all(fingerprint((source / p).read_bytes().hex()) == h for p, h in original_hashes.items())
    atomic_write_json(root / 'acceptance_report.json', result)
    print(json.dumps({'status': result['status'], 'method_acceptance': result.get('method_acceptance'),
                      'report': str(root / 'acceptance_report.json')}, ensure_ascii=False))
    return 0 if result.get('method_acceptance') == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
