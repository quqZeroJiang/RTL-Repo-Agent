#!/usr/bin/env python3
"""Calibrate original RealBench module test environments without model/API calls."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zerorepo.config.paths import realbench_root, verilator_bin
from zerorepo.experiments.common import ROOT, atomic_json, tree_fingerprint
from zerorepo.experiments.realbench import discover, inspect, snapshot, calibrate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, default=realbench_root())
    parser.add_argument('--output-root', type=Path, default=ROOT / 'rtl_experiments')
    parser.add_argument('--toolchain-bin', default=verilator_bin())
    parser.add_argument('--tasks', nargs='+', default=['all'])
    parser.add_argument('--workers', type=int, choices=range(1, 6), default=3)
    args = parser.parse_args()
    tasks = discover(args.dataset.resolve())
    if args.tasks != ['all']:
        unknown = set(args.tasks) - tasks.keys()
        if unknown:
            parser.error('Unknown modules: ' + ', '.join(sorted(unknown)))
        tasks = {name: tasks[name] for name in dict.fromkeys(args.tasks)}
    run = args.output_root.resolve() / '_calibrations/realbench/audits' / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    run.mkdir(parents=True)
    report = {'dataset': str(args.dataset.resolve()), 'directory': str(run), 'tasks': {}}
    def check(item):
        name, task = item
        inspection = inspect(task)
        if inspection['errors']:
            return name, {'status': 'blocked', 'errors': inspection['errors']}
        public = run / 'inputs' / name
        desc = {**task, **snapshot(task, public, run / 'oracles' / name),
                'snapshot': str(public), 'input_fingerprint': tree_fingerprint(public), 'toolchain_bin': args.toolchain_bin}
        answer = calibrate(desc, args.output_root.resolve() / '_calibrations/realbench')
        desc['calibration'] = answer
        atomic_json(run / 'descriptors' / (name + '.json'), desc)
        return name, answer
    print('Calibration report: ' + str(run / 'summary.json'), flush=True)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(check, item): item[0] for item in tasks.items()}
        for future in as_completed(futures):
            try:
                name, answer = future.result()
            except Exception as exc:
                name, answer = futures[future], {'status': 'tool_error', 'message': f'{type(exc).__name__}: {exc}'}
            report['tasks'][name] = answer
            atomic_json(run / 'summary.json', report)
            print(f"{len(report['tasks'])}/{len(tasks)} {name}: {answer['status']} {answer.get('failure_kind', '')}", flush=True)
    return 0 if all(r['status'] == 'pass' for r in report['tasks'].values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
