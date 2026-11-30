"""Revision-local investigation, observations and soft guidance shared by all tools.

This module never authorizes, rejects or scores an RTL patch.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import time
import uuid


HYPOTHESIS_FIELDS = {
    'investigation_id': {'type': 'string'}, 'statement': {'type': 'string'},
    'target_node_ids': {'type': ['array', 'null'], 'items': {'type': 'string'}},
    'predicted_observation': {'type': 'string'},
    'observation_ids': {'type': ['array', 'null'], 'items': {'type': 'string'}},
    'assessment': {'type': 'string', 'enum': ['proposed', 'supported', 'refuted', 'inconclusive']},
    'hypothesis_id': {'type': ['string', 'null']},
}
PROBE_FIELDS = {
    'investigation_id': {'type': ['string', 'null']},
    'hypothesis_id': {'type': ['string', 'null']},
    'purpose': {'type': 'string'},
    'detail': {'type': 'string', 'enum': ['auto', 'summary', 'full']},
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def dynamic_evidence_available(output, wave):
    return Path(wave).is_file() and not re.search(
        r'timeout|timed out|compilation failed|%Error|no .*summary found', output or '', re.I)


class InvestigationSupport:
    def __init__(self, tools):
        self.tools = tools
        self.state = tools.state

    @property
    def guided(self):
        return self.state.input.diagnosis_policy == 'kg_guided'

    def revision(self):
        return {'source_hash': self.tools._structure_index().revision, **self.tools._trace_revision()}

    def ledger(self):
        revision = self.revision()
        path = self.tools._investigation_store().root / ('observations_' + digest(revision) + '.json')
        if path.is_symlink():
            raise ValueError('Observation ledger cannot be a symlink')
        data = json.loads(path.read_text()) if path.is_file() else {
            'schema_version': 1, 'revision': revision, 'requests': {}, 'observations': {},
            'repeat_count': 0, 'progress': '', 'automatic_trace_calls': 0, 'agent_trace_calls': 0}
        return path, data

    @staticmethod
    def save_ledger(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(data, ensure_ascii=False, default=str))
        temporary.chmod(0o600)
        temporary.replace(path)

    def event(self, event, **fields):
        self.state.journal.append_jsonl('investigation_journal.jsonl', {
            'event': event, 'timestamp': time.time(), 'revision': self.revision(), **fields})

    def current(self, identifier=None):
        return self.tools._investigation_store().read(identifier or self.state.active_investigation_id)

    def ensure(self, *, parent_id=''):
        if not self.guided or self.state.last_sim.is_pass:
            return self.summary()
        current = self.current()
        parent = self.current(parent_id) if parent_id else current
        if current.get('revision') == self.revision():
            return self.summary()
        from .trace_report import _extract_fail_signals_and_time
        output = self.state.last_sim_output
        try:
            output = json.loads(output).get('stdout', output)
        except (ValueError, AttributeError):
            pass
        _, failures = _extract_fail_signals_and_time(output)
        failures = sorted((f for f in failures if f.get('sig')), key=lambda f: f['time'])
        divergence = self.state.last_divergence_summary or {}
        first = divergence.get('first_divergence') or {}
        if not failures and first.get('signal'):
            failures = [{'sig': first['signal'], 'time': first.get('time')}]
        inherited_failure = False
        if not failures and not self.state.dynamic_evidence_available:
            failures = parent.get('failure_outputs', [])
            if not failures:
                original = self.state.input.sim_failed_log
                try:
                    original = json.loads(original).get('stdout', original)
                except (ValueError, AttributeError):
                    pass
                _, failures = _extract_fail_signals_and_time(original)
                failures = [f for f in failures if f.get('sig')]
            inherited_failure = True
        if not failures:
            return {'method_status': 'degraded', 'degraded_reasons': ['failure_output_unavailable'],
                    'investigation_id': None, 'recommended_next_calls': [{'tool': 'run_check', 'args': {'mode': 'first_divergence'}}]}
        failure = failures[0]
        # The shared trace tool handles exact instance identity and conservative sampling.
        result = self.tools.trace_signal_cause(
            self.state.input.top_module or self.state.input.module_name,
            failure['sig'], time=failure['time'], mode='cone', max_depth=3, max_nodes=100,
            expected_value=first.get('ref') if first.get('signal') == failure['sig'] and first.get('time') == failure['time'] else None,
            _origin='automatic')
        identifier = result.get('investigation_id')
        if identifier:
            data = self.current(identifier)
            data['parent_investigation_id'] = parent_id or current.get('investigation_id')
            data['failure_outputs'] = failures
            data['failure_source'] = 'parent_failure_hint' if inherited_failure else 'current_failure'
            data['degraded_reasons'] = list(result.get('missing_evidence', []))
            if result.get('status') == 'static_only':
                data['degraded_reasons'].append('dynamic_evidence_unavailable')
            if result.get('warnings'):
                data['degraded_reasons'].append('incomplete_structure')
            kg = self.state.kg_service
            if kg is None or not getattr(kg, 'is_enabled', lambda: False)():
                data['degraded_reasons'].append('kg_unavailable_local_ast_used')
            self.tools._investigation_store().write(data)
        self.event('automatic_seed', status=result.get('status'), investigation_id=identifier,
                   failure=failure, degraded_reasons=data.get('degraded_reasons', []) if identifier else result.get('missing_evidence', []))
        return self.summary() if identifier else {
            'method_status': 'degraded', 'investigation_id': None,
            'degraded_reasons': [result.get('status', 'trace_unavailable')],
            'failure_outputs': failures, 'trace_status': result}

    def traced(self, result, origin):
        if not result.get('investigation_id'):
            return
        path, data = self.ledger()
        key = 'automatic_trace_calls' if origin == 'automatic' else 'agent_trace_calls'
        data[key] += 1
        self.save_ledger(path, data)
        self.event('trace', origin=origin, investigation_id=result['investigation_id'],
                   node_count=len(result.get('nodes', [])), frontier_count=len(result.get('frontier', [])),
                   continued_frontier=result.get('provenance', {}).get('continued_frontier', False))

    def summary(self):
        data = self.current()
        if data.get('status') == 'not_found':
            return self.state.investigation_diagnostic or {'investigation_id': None}
        stale = data.get('revision') != self.revision()
        frontier = data.get('frontier', [])[:3]
        reasons = data.get('degraded_reasons', [])
        _, ledger = self.ledger()
        recent = [ledger['observations'][i] for i in data.get('observation_ids', [])[-3:]
                  if i in ledger['observations']]
        result = {'investigation_id': data['investigation_id'], 'revision': data['revision'], 'stale': stale,
                'failure_source': data.get('failure_source', 'current_failure'),
                'method_status': 'stale' if stale else 'degraded' if reasons else 'active',
                'degraded_reasons': reasons, 'failure_outputs': data.get('failure_outputs', []),
                'counts': {k: len(data.get(k, [])) for k in ('nodes', 'edges', 'candidates', 'frontier', 'agent_hypotheses', 'observation_ids')},
                'frontier': frontier, 'recent_observation_ids': data.get('observation_ids', [])[-3:],
                'recent_observations': [{k: o[k] for k in ('observation_id', 'request', 'associations')} for o in recent],
                'hypotheses': data.get('agent_hypotheses', [])[-3:],
                'recommended_next_calls': [f['recommended_call'] for f in frontier if f.get('recommended_call')]}
        if self.state.autonomous_debug:
            nodes = {n['node_id']: n for n in data.get('nodes', []) + data.get('frontier', [])}
            result['dependency_paths'] = [{
                'source': {k: nodes.get(edge.get('source'), {}).get(k) for k in ('module', 'signal', 'hierarchy_path', 'time')},
                'target': {k: nodes.get(edge.get('target'), {}).get(k) for k in ('module', 'signal', 'hierarchy_path', 'time')},
                'relation': edge.get('relation'), 'reason': edge.get('reason')}
                for edge in data.get('edges', [])[:6]]
            candidates = []
            for candidate in data.get('candidates', [])[:3]:
                ref = candidate.get('code_ref', {})
                snippet = ''
                path = Path(ref.get('path', ''))
                root = self.tools._structure_index().root
                if not stale and path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root):
                    start = max(0, int(ref.get('start_line', 1)) - 1)
                    lines = path.read_text(errors='replace').splitlines()
                    snippet = '\n'.join(lines[start:min(int(ref.get('end_line', start + 1)), start + 10)])[:1200]
                candidates.append({**{k: candidate.get(k) for k in ('signal', 'hierarchy_path', 'classification',
                                    'reason', 'missing_evidence')},
                                   'code_ref': {k: ref.get(k) for k in ('module_name', 'path', 'rtl_block_id',
                                                'start_line', 'end_line', 'source_hash')}, 'code_excerpt': snippet})
            result['code_candidates'] = candidates
            result['missing_evidence'] = list(dict.fromkeys(str(reason) for c in data.get('candidates', [])
                                                           for reason in c.get('missing_evidence', [])))[:8]
            if candidates:
                candidate = candidates[0]
                result['recommended_next_calls'].append({'tool': 'read_module_semantics', 'args': {
                    'module_name': candidate['code_ref']['module_name'], 'focus_signals': [candidate['signal']],
                    'focus_blocks': [candidate['code_ref']['rtl_block_id']]}})
        return result

    def hypothesis(self, investigation_id, statement='', target_node_ids=None, predicted_observation='',
                   observation_ids=None, assessment='proposed', hypothesis_id=None):
        store = self.tools._investigation_store()
        data = store.read(investigation_id)
        if data.get('status') == 'not_found':
            return {'status': 'investigation_not_found'}
        if data['revision'] != self.revision():
            return {'status': 'stale_investigation'}
        if assessment not in {'proposed', 'supported', 'refuted', 'inconclusive'}:
            return {'status': 'invalid_assessment'}
        nodes = {n['node_id'] for n in [*data['nodes'], *data['frontier']]}
        if set(target_node_ids or []) - nodes:
            return {'status': 'unknown_target_node'}
        _, ledger = self.ledger()
        if set(observation_ids or []) - set(ledger['observations']):
            return {'status': 'unknown_observation'}
        prior = next((h for h in data['agent_hypotheses'] if h['hypothesis_id'] == hypothesis_id), None)
        if hypothesis_id and prior is None:
            return {'status': 'hypothesis_not_found'}
        if not prior and not statement.strip():
            return {'status': 'statement_required'}
        hypothesis = {**(prior or {}), 'hypothesis_id': hypothesis_id or 'hypothesis_' + uuid.uuid4().hex[:16],
                      'assessment': assessment, 'assessment_source': 'agent_interpretation'}
        for key, value in [('statement', statement), ('target_node_ids', target_node_ids),
                           ('predicted_observation', predicted_observation), ('observation_ids', observation_ids)]:
            if value is not None and (value != '' or key not in hypothesis):
                hypothesis[key] = value
        if prior != hypothesis:
            data['hypothesis_updates'] = data.get('hypothesis_updates', 0) + 1
        data['agent_hypotheses'] = [h for h in data['agent_hypotheses'] if h['hypothesis_id'] != hypothesis['hypothesis_id']] + [hypothesis]
        store.write(data)
        self.event('hypothesis', investigation_id=investigation_id, hypothesis=hypothesis)
        return {'status': 'ok', 'investigation_id': investigation_id, 'hypothesis': hypothesis}

    def probe(self, request, execute, *, investigation_id=None, hypothesis_id=None, purpose='', detail='auto'):
        if detail not in {'auto', 'summary', 'full'}:
            return {'status': 'invalid_detail', 'allowed': ['auto', 'summary', 'full']}
        path, ledger = self.ledger()
        request_key = digest(request)
        cached_id = ledger['requests'].get(request_key)
        cache_hit = cached_id in ledger['observations']
        raw = deepcopy(ledger['observations'][cached_id]['result']) if cache_hit else execute()
        obs_id = cached_id if cache_hit else 'observation_' + digest([ledger['revision'], request, raw])[:24]
        new = obs_id not in ledger['observations']
        observation = ledger['observations'].setdefault(obs_id, {
            'observation_id': obs_id, 'revision': ledger['revision'], 'request': request,
            'result': deepcopy(raw), 'associations': []})
        ledger['requests'][request_key] = obs_id
        data = self.current(investigation_id)
        warnings = []
        valid = data.get('status') != 'not_found' and data.get('revision') == ledger['revision']
        hypothesis = next((h for h in data.get('agent_hypotheses', []) if h['hypothesis_id'] == hypothesis_id), None)
        linked = bool(valid and hypothesis_id and hypothesis)
        if investigation_id and not valid:
            warnings.append('invalid_or_stale_investigation; observation was not attached')
        if hypothesis_id and not hypothesis:
            warnings.append('unknown_hypothesis; observation remains unlinked')
        if valid:
            if obs_id not in data['observation_ids']:
                data['observation_ids'].append(obs_id)
            if linked:
                association = {'investigation_id': data['investigation_id'], 'hypothesis_id': hypothesis_id, 'purpose': purpose}
                if association not in observation['associations']:
                    observation['associations'].append(association)
            self.tools._investigation_store().write(data)
        progress = digest([data.get('investigation_id'), len(data.get('nodes', [])), len(data.get('edges', [])), data.get('hypothesis_updates', 0)])
        ledger['repeat_count'] = 0 if new or progress != ledger['progress'] else ledger['repeat_count'] + 1
        ledger['progress'] = progress
        self.save_ledger(path, ledger)
        result = deepcopy(raw)
        result.update(observation_id=obs_id, evidence_revision=ledger['revision'], request=request,
                      cache_hit=cache_hit, hypothesis_linked=linked, purpose=purpose, detail=detail)
        if warnings:
            result['association_warnings'] = warnings
        if self.guided:
            result['investigation'] = self.summary()
            if not linked:
                result['association_hint'] = 'Optionally record a hypothesis and cite this observation; waveform access remains available.'
            if ledger['repeat_count'] >= 3:
                result['guidance'] = {'reason': 'three_probes_without_new_observation_or_investigation_progress',
                                      'suggestion': 'Reuse existing evidence, update the hypothesis, or trace the unresolved frontier.',
                                      'investigation': self.summary()}
        if detail in {'auto', 'summary'}:
            from .wave_view import summarize_wave
            failure_time = getattr(self.state.last_sim, 'first_fail_time', None)
            result = summarize_wave(result, failure_time=failure_time)
        self.event('probe', observation_id=obs_id, cache_hit=cache_hit, new_observation=new,
                   hypothesis_linked=linked, investigation_id=data.get('investigation_id') if valid else None,
                   request=request, raw_characters=len(json.dumps(raw, default=str)),
                   returned_characters=len(json.dumps(result, default=str)))
        return result

    def read_observation(self, observation_id, offset=0, limit=80):
        if not re.fullmatch(r'observation_[0-9a-f]{24}', observation_id or ''):
            return {'status': 'invalid_observation_id'}
        _, ledger = self.ledger()
        observation = ledger['observations'].get(observation_id)
        if observation is None:
            return {'status': 'observation_unavailable_for_revision', 'observation_id': observation_id,
                    'evidence_revision': ledger['revision']}
        if observation['revision'] != ledger['revision']:
            return {'status': 'stale_observation', 'observation_id': observation_id}
        offset, limit = max(0, int(offset)), max(1, min(int(limit), 500))
        raw = deepcopy(observation['result'])
        rows = raw.get('rows', [])
        raw.update(rows=rows[offset:offset + limit], total_rows=len(rows), offset=offset,
                   next_offset=offset + limit if offset + limit < len(rows) else None,
                   observation_id=observation_id, evidence_revision=ledger['revision'],
                   request=observation['request'], scope='stored_query_rows',
                   continuation_hint='For source-truncated queries, probe a narrower or subsequent time range.')
        raw['row_count'] = len(raw['rows'])
        self.event('read_observation', observation_id=observation_id, offset=offset,
                   returned_characters=len(json.dumps(raw, default=str)))
        return raw

    def page(self, identifier, offset=0, limit=100):
        result = self.tools._investigation_store().page(identifier, offset, limit)
        if result.get('status') != 'ok':
            return result
        revision = result['revision']
        ledger_path = self.tools._investigation_store().root / ('observations_' + digest(revision) + '.json')
        ledger = json.loads(ledger_path.read_text()) if ledger_path.is_file() and not ledger_path.is_symlink() else {}
        # Raw rows remain in the private ledger and are retrieved through probe(detail=full).
        result['observations'] = [{k: v for k, v in ledger.get('observations', {}).get(i, {}).items() if k != 'result'}
                                  for i in result.get('observation_ids', [])]
        for observation in result['observations']:
            raw = ledger.get('observations', {}).get(observation.get('observation_id'), {}).get('result', {})
            from .wave_view import summarize_wave
            observation['observed_result'] = summarize_wave(raw)
        result['progress'] = {k: ledger.get(k, 0) for k in ('automatic_trace_calls', 'agent_trace_calls', 'repeat_count')}
        return result
