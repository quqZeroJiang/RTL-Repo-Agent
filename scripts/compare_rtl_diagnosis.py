#!/usr/bin/env python3
"""Prepare an isolated free/kg_guided comparison; model calls require --run.

Both arms start from identical copied RTL/specs and fresh verifier evidence.
The original run is never resumed, edited or overwritten.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--descriptor', type=Path, required=True)
    parser.add_argument('--output-root', type=Path, required=True)
    parser.add_argument('--config', type=Path, default=Path(__file__).resolve().parents[1] / 'configs/zerorepo_config.yaml')
    parser.add_argument('--baseline', choices=['initial', 'accepted'], default='initial')
    parser.add_argument('--trials', type=int, default=30)
    parser.add_argument('--timeout', type=int, default=10800)
    parser.add_argument('--run', action='store_true', help='Launch real verifier/model calls and write new experiment outputs')
    parser.add_argument('--fault-location', help='Optional ground-truth RTL path:line for candidate-hit statistics')
    args = parser.parse_args()
    parent = json.loads(args.descriptor.read_text())
    if parent.get('verification_backend', 'trusted_case') != 'trusted_case':
        parser.error('This comparison entry supports trusted-case descriptors only')
    if args.trials < 1 or args.timeout < 1:
        parser.error('trials and timeout must be positive')
    output = args.output_root.resolve()
    for protected in (Path(parent['private_root']).resolve(), Path(parent['task_root']).resolve()):
        if output.is_relative_to(protected) or protected.is_relative_to(output):
            parser.error('Experiment output must be disjoint from the source run')
    if output.exists():
        parser.error('Use a new output directory; existing experiments are never overwritten')
    private = Path(parent['private_root'])
    source = private / ('launcher_baseline/merged' if args.baseline == 'initial' else 'accepted_baseline/merged')
    if not source.is_dir():
        parser.error('Selected source baseline is unavailable')
    plan = {'policies': ['free', 'kg_guided'], 'source_rtl': str(source), 'trials_per_arm': args.trials,
            'timeout_per_arm': args.timeout, 'output_root': str(output), 'model_calls_enabled': args.run}
    if not args.run:
        print(json.dumps(plan, indent=2)); return
    import yaml
    from dataclasses import replace
    from zerorepo.rtl_impl.codex_debug.schemas import CodexDebugRunDescriptor
    from zerorepo.rtl_impl.codex_debug.runner import CodexDebugRunner
    from zerorepo.rtl_impl.debug_agent.adapters import debug_openai_config_from_planner_config
    from zerorepo.rtl_impl.debug_agent.debug_runner import RtlDebugConfig
    from zerorepo.rtl_impl.debug_agent.system_debug_runner import SystemSimReviewer
    from analyze_rtl_investigation import analyze
    config = yaml.safe_load(args.config.read_text())
    shared = debug_openai_config_from_planner_config(config['llm'])
    settings = RtlDebugConfig.from_mapping(config.get('rtl_debug'), openai_config=shared)
    original = CodexDebugRunDescriptor.model_validate(parent)
    output.mkdir(parents=True)
    frozen = output / 'frozen'
    shutil.copytree(source, frozen / 'rtl')
    shutil.copytree(original.spec_root, frozen / 'spec')
    from zerorepo.rtl_impl.codex_debug.history import tree_manifest
    plan['source_manifest'] = tree_manifest(frozen / 'rtl')
    plan['spec_manifest'] = tree_manifest(frozen / 'spec')
    results = {}
    for policy in plan['policies']:
        arm = output / policy
        task = arm / 'task'
        hidden = arm / 'private'
        merged = task / 'merged'
        specs = task / 'spec'
        shutil.copytree(frozen / 'rtl', merged)
        shutil.copytree(frozen / 'spec', specs)
        hidden.mkdir()
        initial = hidden / 'initial_verify'
        started = time.monotonic()
        passed, count, evidence = SystemSimReviewer(generated_dir=merged, verify_script=original.verify_script,
            output_dir=initial, timeout=original.verifier_timeout).review()
        if passed:
            results[policy] = {'status': 'initial_pass', 'is_pass': True, 'wall_seconds': time.monotonic() - started}
            continue
        descriptor = CodexDebugRunDescriptor.model_validate({**original.model_dump(),
            'run_id': 'comparison-' + uuid.uuid4().hex[:12], 'task_root': task, 'spec_root': specs,
            'merged_root': merged, 'private_root': hidden, 'debug_workdir': hidden / 'debug_artifacts',
            'top_rtl': merged / original.top_rtl.relative_to(original.merged_root),
            'spec_paths': [specs / p.relative_to(original.spec_root) for p in original.spec_paths],
            'initial_sim_output': evidence, 'initial_sim_output_path': None, 'initial_mismatch_count': count,
            'initial_wave_path': initial / 'wave.vcd' if (initial / 'wave.vcd').exists() else None,
            'max_validation_trials': args.trials, 'validation_trial_offset': 0,
            'codex_session_id': '', 'codex_episode': 1, 'diagnosis_policy': policy,
            'process_event_spool': None, 'process_source_stream': '',
            'kg': original.kg.model_copy(update={'checkpoint_dir': hidden / 'kg_checkpoint'})})
        cfg = replace(settings, diagnosis_policy=policy)
        runner = CodexDebugRunner(codex_bin=cfg.codex_bin, profile=cfg.codex_profile, model=cfg.codex_model,
            llm_config=shared if cfg.codex_use_llm_config else None, timeout=args.timeout, multi_agent=cfg.codex_multi_agent)
        result = runner.run(descriptor)
        (hidden / 'run_result.json').write_text(result.model_dump_json(indent=2))
        results[policy] = {'is_pass': result.is_pass, 'mismatch_count': result.mismatch_count,
                           'wall_seconds': time.monotonic() - started, 'statistics': analyze(hidden, args.fault_location)}
        (output / 'comparison.json').write_text(json.dumps({'plan': plan, 'results': results}, indent=2))
    (output / 'comparison.json').write_text(json.dumps({'plan': plan, 'results': results}, indent=2))
    print(json.dumps(results, indent=2))


if __name__ == '__main__':
    main()
