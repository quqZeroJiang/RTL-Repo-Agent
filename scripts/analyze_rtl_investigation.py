#!/usr/bin/env python3
"""Summarize recorded diagnostics; optionally replay a baseline in temporary storage.

No model requests or writes to the input run are performed.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def lines(path):
    if not path.is_file():
        return []
    records = []
    for line in path.read_text().splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


def localization_hits(root, fault_location):
    """Compare recorded candidates with an optional external path:line label."""
    path, separator, line = fault_location.rpartition(':')
    if not separator or not path or not line.isdecimal() or int(line) < 1:
        raise ValueError('fault-location must be a relative RTL path and positive line: leaf.sv:12')
    target = Path(path)
    if target.is_absolute() or '..' in target.parts:
        raise ValueError('fault-location must use a relative RTL path')
    hits = []
    for record in sorted((Path(root) / 'investigation_state').glob('investigation_*.json')):
        if record.is_symlink():
            continue
        data = json.loads(record.read_text())
        for candidate in data.get('candidates', []):
            ref = candidate.get('code_ref', {})
            actual = Path(ref.get('path', ''))
            if actual.parts[-len(target.parts):] == target.parts and ref.get('start_line', 0) <= int(line) <= ref.get('end_line', -1):
                hits.append({'investigation_id': data.get('investigation_id'),
                             'revision': data.get('revision'), 'hierarchy_path': candidate.get('hierarchy_path'),
                             'module': ref.get('module_name'), 'start_line': ref['start_line'], 'end_line': ref['end_line']})
    return {'fault_location': fault_location, 'candidate_hit': bool(hits), 'hits': hits,
            'scope': 'all_recorded_revisions',
            'note': 'Candidate inclusion checks localization recall; it does not prove the agent selected the root cause.'}


def analyze(root, fault_location=None):
    root = Path(root)
    events = lines(root / 'journal/investigation_journal.jsonl')
    probes = [e for e in events if e.get('event') == 'probe']
    traces = [e for e in events if e.get('event') == 'trace']
    tool_counts = Counter()
    usage = Counter()
    native_events = Counter()
    actions = Counter()
    probe_characters = 0
    sources = sorted(root.glob('codex_trace_episode_*.jsonl'))
    if not sources:
        sources = [p for p in (root / 'codex_events.jsonl', root / 'codex_trace.jsonl') if p.is_file()][:1]
    for e in (event for source in sources for event in lines(source)):
        item = e.get('item', {})
        if e.get('type') == 'item.completed' and item.get('type') == 'mcp_tool_call':
            tool_counts[item.get('tool')] += 1
            if item.get('tool') == 'probe_vcd':
                probe_characters += len(json.dumps(item.get('result', {}), ensure_ascii=False))
            if item.get('tool') == 'validate_rtl_changes':
                arguments = item.get('arguments') or {}
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except ValueError:
                        arguments = {}
                actions[arguments.get('action', 'unknown')] += 1
        if e.get('type') == 'item.completed' and item.get('type') in {'command_execution', 'file_change'}:
            native_events[item['type']] += 1
        if e.get('type') == 'turn.completed':
            usage.update({k: v for k, v in e.get('usage', {}).items() if isinstance(v, (int, float))})
    transactions = lines(root / 'journal/codex_validation_journal.jsonl')
    validations = [e for e in transactions if e.get('event') == 'evaluate']
    status_path = root / 'debug_status.json'
    status = json.loads(status_path.read_text()) if status_path.is_file() else {}
    seeds = [e for e in events if e.get('event') == 'automatic_seed']
    degradations = [e for e in seeds if e.get('status') != 'ok' or e.get('degraded_reasons')]
    degradations += [e for e in events if e.get('event') == 'method_degraded']
    timestamps = [e['timestamp'] for e in events if isinstance(e.get('timestamp'), (int, float))]
    result = {
        'tool_calls': dict(tool_counts), 'automatic_trace_calls': sum(e.get('origin') == 'automatic' for e in traces),
        'agent_trace_calls': sum(e.get('origin') == 'agent' for e in traces),
        'probe_calls': tool_counts.get('probe_vcd', len(probes)),
        'recorded_probe_observations': len(probes),
        'observation_instrumentation_available': bool(probes),
        'cached_probes': sum(bool(e.get('cache_hit')) for e in probes) if probes else None,
        'new_observations': sum(bool(e.get('new_observation')) for e in probes) if probes else None,
        'hypothesis_linked_probes': sum(bool(e.get('hypothesis_linked')) for e in probes) if probes else None,
        'probe_payload_characters': sum(e.get('returned_characters', 0) for e in probes) if events else probe_characters,
        'hypothesis_updates': sum(e.get('event') == 'hypothesis' for e in events),
        'degraded_seeds': len(degradations),
        'degradation_reasons': dict(Counter(str(reason) for e in degradations for reason in e.get('degraded_reasons', []))),
        'validation_trials': status.get('budgets', {}).get('validation_trials', len(validations)),
        'patch_attempts': status.get('budgets', {}).get('validation_trials', len(validations)),
        'recorded_evaluations': len(validations),
        'accepted_candidates': sum(e.get('event') == 'accept' for e in transactions),
        'rolled_back_candidates': sum(e.get('event') == 'rollback' for e in transactions),
        'validation_tool_actions': dict(actions), 'native_events': dict(native_events),
        'event_sources': [p.name for p in sources], 'latest': status.get('latest', {}),
        'recorded_token_usage': dict(usage),
        'observation_log_span_seconds': max(timestamps) - min(timestamps) if timestamps else None,
        'frontier_continuations': sum(e.get('origin') == 'agent' and e.get('continued_frontier', False) for e in traces),
        'note': 'Counters measure recorded behavior, not proof of root-cause correctness. Log span includes pauses; benchmark wall time is reported separately by the comparison runner.',
    }
    if fault_location:
        result['localization'] = localization_hits(root, fault_location)
    return result


def replay(root):
    import shutil
    from zerorepo.rtl_impl.repo_react.schemas import RepoReActInput, SimSnapshot
    from zerorepo.rtl_impl.repo_react.tools import RepoReActTools, RepoReActToolState
    from zerorepo.rtl_impl.repo_react.journal import RepoReActJournal
    from zerorepo.rtl_impl.debug_agent.investigation import dynamic_evidence_available
    root = Path(root)
    descriptor = json.loads((root / 'run_descriptor.json').read_text())
    state = json.loads((root / 'session_state.json').read_text())
    with tempfile.TemporaryDirectory(prefix='rtl-investigation-replay-') as directory:
        temporary = Path(directory)
        rtl = temporary / 'rtl'
        shutil.copytree(root / 'accepted_baseline/merged', rtl)
        artifacts = temporary / 'artifacts'; artifacts.mkdir()
        wave = root / 'accepted_baseline/artifacts/wave.vcd'
        if wave.is_file():
            shutil.copy2(wave, artifacts / 'wave.vcd')
        output = state.get('accepted_sim_output', '')
        inp = RepoReActInput(module_name=descriptor['planner_module_name'], top_module=descriptor['top_module'],
            diagnosis_policy='kg_guided', workspace_root=temporary, debug_workdir=artifacts,
            rtl_path=rtl / Path(descriptor['top_rtl']).name, merged_file=rtl / Path(descriptor['top_rtl']).name,
            rtl_root=rtl, sim_failed_log=output)
        context = RepoReActToolState(input=inp, sim_reviewer=None, journal=RepoReActJournal(temporary / 'journal'),
            last_sim=SimSnapshot.model_validate(state.get('accepted_sim') or {}), last_sim_output=output,
            dynamic_evidence_available=dynamic_evidence_available(output, artifacts / 'wave.vcd'))
        tools = RepoReActTools(context)
        tools._refresh_trace(output)
        investigation = tools.ensure_signal_investigation()
        from zerorepo.rtl_impl.debug_agent.trace_report import _extract_topmodule_ports
        result = {'ports': _extract_topmodule_ports(inp.rtl_path.read_text(), inp.top_module),
                  'investigation': investigation}
        vcd = tools._load_vcd()
        if vcd is not None:
            aliases = [name for name in vcd.signals if 'text_out_dut' in name.split('.')[-1]]
            if aliases:
                full = tools.probe_vcd(aliases[:1], max_rows=80, detail='full')
                compact = tools.probe_vcd(aliases[:1], max_rows=80)
                result['probe_replay'] = {'status': compact.get('status'),
                    'full_rows': len(full.get('rows', [])), 'summary_rows': len(compact.get('rows', [])),
                    'full_characters': len(json.dumps(full)), 'summary_characters': len(json.dumps(compact)),
                    'same_observation': full.get('observation_id') == compact.get('observation_id')}
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--replay', action='store_true')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--fault-location', help='Optional external ground-truth label, e.g. leaf.sv:12')
    args = parser.parse_args()
    if args.output and args.output.resolve().is_relative_to(args.private_root.resolve()):
        parser.error('Analysis output must be outside the input run')
    result = analyze(args.private_root, args.fault_location)
    if args.replay:
        result['offline_replay'] = replay(args.private_root)
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(rendered + '\n')
    print(rendered)


if __name__ == '__main__':
    main()
