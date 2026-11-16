"""Revision-local hybrid dependency tracing and persistent investigation records.

The source index uses the same AST wiring facts as the stored KG. Candidate
indices are overlays: they never mutate the accepted Neo4j partition.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import deque
from dataclasses import asdict
from pathlib import Path

from zerorepo.rtl_impl.rtl_kg.structure import StructureIndex
from .expressions import Value, evaluate, guards, width_of


def identity(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:24]


def target_key(target, revision):
    return identity({'revision': revision, **{key: target.get(key) for key in
        ('module', 'hierarchy_path', 'signal', 'bit_range', 'time', 'sampling_mode')}})


def segments(expression, widths):
    """Constant-select/concatenation wiring, in least-significant-first order."""
    raw = expression.strip()
    if raw.startswith('{') and raw.endswith('}'):
        # Nested concatenations use a balanced split, never string eval.
        parts, start, depth = [], 1, 0
        for i in range(1, len(raw) - 1):
            if raw[i] in '{([': depth += 1
            elif raw[i] in '})]': depth -= 1
            elif raw[i] == ',' and depth == 0:
                parts.append(raw[start:i]); start = i + 1
        parts.append(raw[start:-1])
        result = []
        for part in reversed(parts):
            lanes = segments(part, widths)
            if lanes is None: return None
            result.extend(lanes)
        return result
    match = re.fullmatch(r'([A-Za-z_$][\w$]*)(?:\s*\[\s*(\d+)\s*(?::\s*(\d+)\s*)?\])?', raw)
    if match:
        name = match[1]
        if match[2] is not None:
            high, low = int(match[2]), int(match[3] or match[2])
        else:
            width = width_of(widths.get(name))
            if width is None: return None
            # Ascending packed declarations need elaborated lane mapping.
            declared = re.fullmatch(r'\[(\d+):(\d+)\]', str(widths.get(name, '')).replace(' ', ''))
            if declared and int(declared[1]) < int(declared[2]): return None
            low = int(declared[2]) if declared else 0
            high = low + width - 1
        if high < low: return None
        return [(name, high, low)]
    constant = evaluate(raw, {})
    return [(None, constant.width - 1, 0)] if constant else None


def map_inputs(expression, widths, wanted=None):
    lanes = segments(expression, widths)
    if lanes is None: return None
    total = sum(high - low + 1 for _, high, low in lanes)
    want_high, want_low = wanted if wanted is not None else (total - 1, 0)
    result, offset = [], 0
    for name, high, low in lanes:
        width = high - low + 1
        a, b = min(want_high, offset + width - 1), max(want_low, offset)
        if name and a >= b:
            result.append((name, [low + a - offset, low + b - offset]))
        offset += width
    return result


class TraceEngine:
    def __init__(self, index: StructureIndex, vcd=None, revision=None, dut_instance=None):
        self.index, self.vcd = index, vcd
        self.revision = {'source_hash': index.revision, **(revision or {})}
        self.resolved = {}
        self.dut_instance = dut_instance

    def sample(self, hierarchy_path, signal, time, inclusive=True):
        if self.vcd is None or time is None: return None
        from .trace_report import _vcd_signal_names, _vcd_time_values, _vcd_value_at
        names = _vcd_signal_names(self.vcd)
        # Match the entire relative hierarchy under the known DUT root.
        root_pattern = re.compile(r'\.(?:' + (re.escape(self.dut_instance) if self.dut_instance else 'dut|uut|u_dut') + r')\.', re.I)
        root_candidates = {name[:match.end() - 1] for name in names if (match := root_pattern.search(name))}
        relative = '.'.join(part for part in (hierarchy_path, signal) if part)
        candidates = [name for name in names if any(
            name == root + '.' + relative or name.startswith(root + '.' + relative + '[')
            for root in root_candidates)]
        if not candidates and not root_candidates:
            suffix = '.' + relative
            candidates = [name for name in names if name.endswith(suffix) or
                          re.sub(r'\[[^\]]+\]$', '', name).endswith(suffix)]
            if not hierarchy_path:
                # Verifier output aliases are only valid at the root.
                aliases = [name for name in names if name.split('.')[-1] == signal + '_dut']
                candidates = aliases or candidates
        if len(candidates) != 1:
            return None
        full = candidates[0]
        self.resolved[(hierarchy_path, signal)] = full
        tv = _vcd_time_values(self.vcd, full)
        return _vcd_value_at(tv, time, inclusive=inclusive) if tv is not None else None

    def event(self, path, block, time, edge_active):
        if self.vcd is None or time is None: return None
        from .trace_report import _vcd_time_values
        events = re.findall(r'\b(posedge|negedge)\s+([A-Za-z_$][\w$]*)', block.code.split('begin', 1)[0])
        matches = []
        for edge, signal in events:
            self.sample(path, signal, time)
            full = self.resolved.get((path, signal))
            tv = _vcd_time_values(self.vcd, full) if full else None
            if not tv: continue
            previous = None
            for t, value in tv:
                if t > time or (edge_active and t == time): break
                if previous is not None and ((edge == 'posedge' and previous == '0' and value == '1') or
                                              (edge == 'negedge' and previous == '1' and value == '0')):
                    matches.append((t, signal, len(events) > 1 and signal != events[0][1]))
                previous = value
        if not matches:
            return None
        latest = max(item[0] for item in matches)
        at_edge = [item for item in matches if item[0] == latest]
        return at_edge[0] if len(at_edge) == 1 else None

    def code_ref(self, module, block):
        offset = module['sl'] - 1
        return {'module_name': module['name'], 'rtl_block_id': block.id,
                'rtl_block_ref': f'{module["name"]}:{block.id}', 'path': module['source_path'],
                'kind': block.kind, 'clocking': block.clocking,
                'start_line': block.start_line + offset, 'end_line': block.end_line + offset,
                'writes': list(block.writes), 'reads': list(block.reads),
                'source_hash': hashlib.sha256(block.code.encode()).hexdigest(), 'revision': self.revision}

    def trace(self, module_name, signal, time=None, expected=None, *, hierarchy_path=None,
              bit_range=None, mode='step', max_depth=3, max_nodes=100, max_candidates=5,
              sampling_mode='auto'):
        if mode not in {'step', 'cone'} or sampling_mode not in {'auto', 'stable', 'edge_active'}:
            return {'status': 'error', 'error': 'Unsupported trace mode or sampling mode'}
        if bit_range is not None and (len(bit_range) != 2 or any(type(n) is not int or n < 0 for n in bit_range) or bit_range[0] < bit_range[1]):
            return {'status': 'error', 'error': 'bit_range must be [high, low]'}
        paths = [path for path, item in self.index.hierarchy.items() if item['module'] == module_name]
        if hierarchy_path is None:
            if len(paths) != 1:
                return {'status': 'ambiguous_instance' if paths else 'module_unresolved', 'module': module_name,
                        'hierarchy_candidates': paths, 'warnings': self.index.diagnostics}
            hierarchy_path = paths[0]
        if hierarchy_path not in paths:
            return {'status': 'instance_not_found', 'hierarchy_candidates': paths}
        max_depth = 1 if mode == 'step' else max(1, min(int(max_depth), 12))
        max_nodes = max(1, min(int(max_nodes), 1000))
        max_candidates = max(1, min(int(max_candidates), 20))
        root = {'module': module_name, 'hierarchy_path': hierarchy_path, 'signal': signal,
                'bit_range': bit_range, 'time': time, 'sampling_mode': sampling_mode,
                'expected_value': expected}
        queue = deque([(root, 0)])
        visited, nodes, edges, frontier, candidates, mappings = set(), [], [], [], [], []
        while queue and len(nodes) < max_nodes:
            target, depth = queue.popleft()
            key = target_key(target, self.revision)
            if key in visited: continue
            visited.add(key)
            node = {**target, 'node_id': key, 'revision': self.revision}
            dependencies, local, boundary = self.expand(node)
            candidates.extend(local); mappings.extend(boundary)
            nodes.append(node)
            for dep in dependencies:
                dep['expected_value'] = dep.get('expected_value')
                next_key = target_key(dep, self.revision)
                edges.append({'source': key, 'target': next_key, 'relation': dep.get('relation'),
                              'evidence': dep.get('evidence', [])})
                dep['node_id'] = next_key
                frontier.append(dep)
                if depth + 1 < max_depth:
                    queue.append((dep, depth + 1))
        frontier = [item for item in frontier if item['node_id'] not in visited]
        frontier.extend({**target, 'node_id': target_key(target, self.revision)}
                        for target, _ in queue if target_key(target, self.revision) not in visited)
        frontier = list({item['node_id']: item for item in frontier}.values())
        # Prefer boundary navigation, then data paths, while retaining controls.
        frontier.sort(key=lambda item: (-item.get('priority', 0), item['hierarchy_path'], item['signal']))
        candidates.sort(key=lambda item: (-item.get('priority', 0), item['assignment']['start_line']))
        blocks = {identity((c['hierarchy_path'], c['code_ref'])): {**c['code_ref'], 'hierarchy_path': c['hierarchy_path']}
                  for c in candidates}
        for number, dep in enumerate(frontier, 1):
            dep['candidate_id'] = f'F{number}'
            dep['recommended_call'] = {'tool': 'trace_signal_cause', 'args': {
                'module_name': dep['module'], 'signal_name': dep['signal'], 'time': dep['time'],
                'hierarchy_path': dep['hierarchy_path'], 'bit_range': dep.get('bit_range'),
                'sampling_mode': dep['sampling_mode']}, 'candidate_id': dep['candidate_id'], 'reason': dep.get('reason', '')}
        calls = [item['recommended_call'] for item in frontier[:1]]
        calls.append({'tool': 'read_module_semantics', 'args': {'module_name': module_name,
                      'focus_signals': [signal], 'focus_blocks': [c['driver_block_id'] for c in candidates[:max_candidates]]}})
        actual = nodes[0].get('observed_value') if nodes else None
        missing = sorted({item for node in nodes for item in node.get('missing_evidence', [])})
        probes = []
        for candidate in candidates[:max_candidates]:
            if candidate['missing_evidence']:
                names = list(dict.fromkeys([candidate['signal'], *candidate['rhs_observed_values'], *candidate['condition_values']]))
                prefix = '.'.join(p for p in ('dut', candidate['hierarchy_path']) if p)
                probes.append({'tool': 'probe_vcd', 'args': {'signals': [prefix + '.' + name for name in names],
                    'time_range': [max(0, (time or 0) - 10), time or 0], 'mode': 'changes'},
                    'reason': ', '.join(candidate['missing_evidence'])})
        return {'status': 'ok' if self.vcd is not None and time is not None else 'static_only',
            'module': module_name, 'signal': signal, 'hierarchy_path': hierarchy_path,
            'time': time, 'expected_value': expected, 'observed_value': actual,
            'resolved_vcd_path': self.resolved.get((hierarchy_path, signal)),
            'rtl_path': self.index.modules.get(module_name, {}).get('source_path'),
            'driver_candidates': candidates[:max_candidates], 'all_candidates': candidates,
            'next_frontier': frontier[:12], 'frontier_candidates': frontier[:12],
            'frontier_truncated': len(frontier) > 12, 'boundary_mappings': mappings,
            'editable_rtl_blocks': list(blocks.values())[:max_candidates],
            'nodes': nodes, 'edges': edges, 'frontier': frontier,
            'recommended_next_call': calls[0] if frontier else None, 'recommended_next_calls': calls,
            'missing_evidence': missing, 'recommended_probes': probes,
            'focus_context': {'signals': [signal], 'rtl_block_ids': list(dict.fromkeys(c['driver_block_id'] for c in candidates[:max_candidates])),
                              'rtl_block_refs': list(dict.fromkeys(b['rtl_block_ref'] for b in list(blocks.values())[:max_candidates]))},
            'stop_reason': 'node_budget' if queue else 'depth_budget' if frontier else 'terminal',
            'warnings': self.index.diagnostics, 'revision': self.revision,
            'provenance': {'one_hop_only': mode == 'step', 'structure_source': self.index.structure_source,
                           'assignment_count': len(candidates), 'vcd_available': self.vcd is not None}}

    def expand(self, node):
        module = self.index.modules.get(node['module'])
        if module is None:
            node.update(stop_reason='module_unresolved', missing_evidence=['module_definition'])
            return [], [], []
        path, signal, time = node['hierarchy_path'], node['signal'], node['time']
        if module['diagnostics']:
            node['missing_evidence'] = list(module['diagnostics'])
        edge_active = node['sampling_mode'] == 'edge_active'
        actual = self.sample(path, signal, time, inclusive=not edge_active)
        node['observed_value'] = actual
        deps, candidates, mappings = [], [], []
        def add(name, relation, *, owner=None, scope=None, bits=None, at=time, expected=None, evidence=None, reason=''):
            deps.append({'module': owner or node['module'], 'hierarchy_path': path if scope is None else scope,
                'signal': name, 'bit_range': bits, 'time': at, 'sampling_mode': 'stable' if at != time else node['sampling_mode'],
                'expected_value': expected, 'relation': relation, 'boundary': relation.endswith('_boundary'),
                'traceable': True, 'evidence': evidence or [], 'reason': reason})
        direct = [a for a in module['assignments'] if a.lhs == signal]
        if node.get('bit_range'):
            direct = [a for a in direct if self._overlaps(a.lhs_expression or a.lhs, node['bit_range'], module['widths'])]
        block_map = {b.id: b for b in module['blocks']}
        block_states = {}
        # Replay preceding blocking assignments within each process, retaining
        # unknown branch writes as unknown instead of reusing a sampled value.
        for assignment in module['assignments']:
            block = block_map.get(assignment.block_id)
            if not block: continue
            event = self.event(path, block, time, edge_active) if assignment.clocking == 'seq' else None
            sample_time = event[0] if event else time
            state = block_states.setdefault(assignment.block_id, {})
            names = set(assignment.rhs_signals) | set(assignment.condition_signals)
            values = {name: state[name] if name in state else self.sample(path, name, sample_time,
                      inclusive=assignment.clocking != 'seq' or bool(event and event[2] and event[1] == name)) for name in names}
            guard = guards(assignment.condition_exprs, values, module['widths'], module['signed'])
            width = width_of(module['widths'].get(assignment.lhs))
            lhs_lanes = segments(assignment.lhs_expression or assignment.lhs, module['widths'])
            lhs_low = 0
            observed_assignment = actual
            if lhs_lanes and len(lhs_lanes) == 1:
                _, lhs_high, lhs_low = lhs_lanes[0]
                width = lhs_high - lhs_low + 1
                if actual is not None and set(actual) <= {'0', '1'}:
                    observed_assignment = Value(int(actual, 2) >> lhs_low, width).bits()
            computed = evaluate(assignment.rhs_expression, values, module['widths'], module['signed'], width)
            if assignment in direct:
                classification = 'static_dependency'
                reason = 'Static dependency; waveform or sampling evidence is unavailable.'
                if time is not None and self.vcd is not None:
                    if assignment.clocking == 'seq' and not event:
                        classification, reason = 'sampling_unresolved', 'No uniquely observed triggering event is available.'
                    elif guard is False:
                        classification, reason = 'condition_blocks_update', 'Observed guard is false; investigate the selecting control.'
                    elif guard is None or computed is None or module['diagnostics']:
                        classification, reason = 'expression_unknown', 'Missing values or unsupported expression semantics.'
                    elif observed_assignment is not None and set(observed_assignment) <= {'0', '1'}:
                        expected_rhs = computed.value & ((1 << (width or len(actual))) - 1)
                        classification = 'lhs_matches_rhs_continue_upstream' if int(observed_assignment, 2) == expected_rhs else 'assignment_observation_inconsistent'
                        reason = 'Complete expression compared with the observation; branch and sampling limits remain explicit.'
                if (not assignment.rhs_signals and computed is not None and guard is not False
                        and (assignment.clocking != 'seq' or event or self.vcd is None)):
                    classification = 'constant_assignment'
                ref = self.code_ref(module, block)
                detail = asdict(assignment)
                for field in ('rhs_signals', 'condition_signals', 'condition_exprs'):
                    detail[field] = list(detail[field])
                detail['condition_expressions'] = detail['condition_exprs']
                detail.update(start_line=assignment.start_line + module['sl'] - 1,
                              end_line=assignment.end_line + module['sl'] - 1)
                c = {'signal': signal, 'hierarchy_path': path, 'driver_block_id': assignment.block_id,
                     'assignment_id': assignment.id, 'assignment': detail, 'code_ref': ref,
                     'classification': classification, 'reason': reason, 'guard_result': guard,
                     'rhs_observed_values': {n: values[n].bits() if isinstance(values.get(n), Value) else values.get(n) for n in assignment.rhs_signals},
                     'condition_values': {n: values[n].bits() if isinstance(values.get(n), Value) else values.get(n) for n in assignment.condition_signals},
                     'evaluated_rhs': computed.bits() if computed else None, 'lhs_value': actual,
                     'expected': node.get('expected_value'), 'actual': actual, 'event': event,
                     'priority': 100 if classification == 'assignment_observation_inconsistent' else 80 if guard is True else 60,
                     'evidence': [], 'missing_evidence': [], 'revision': self.revision, 'kg_drivers': []}
                if assignment.clocking == 'seq' and not event:
                    c['missing_evidence'].append('triggering_event_and_pre_edge_values')
                if assignment.clocking in {'seq', 'latch'}:
                    c['needs_edge_probe'] = event is None
                    c['sampling_note'] = 'Inspect the triggering event and pre-edge input values.'
                if guard is None or computed is None:
                    c['missing_evidence'].append('guard_or_rhs_semantics')
                c['missing_evidence'].extend(module['diagnostics'])
                node.setdefault('missing_evidence', []).extend(c['missing_evidence'])
                if node.get('expected_value') is not None:
                    c['evidence'].append({'kind': 'output_comparison', 'actual': actual,
                        'expected': node['expected_value'], 'does_not_confirm_root_cause': True})
                if guard is True and computed is not None:
                    c['evidence'].append({'kind': 'observation', 'guard': True, 'rhs': computed.bits(), 'time': sample_time})
                candidates.append(c)
                evidence = [{'assignment_id': assignment.id, 'guard_result': guard, 'time': sample_time}]
                for control in assignment.condition_signals:
                    control_time = sample_time if not event or (event[2] and event[1] == control) else max(0, sample_time - 1)
                    add(control, 'local_condition', at=control_time, evidence=evidence, reason='Control selects this assignment.')
                    deps[-1]['priority'] = 110 if guard is False and self.vcd is not None else 50
                wanted = node.get('bit_range')
                wanted = [min(wanted[0] - lhs_low, (width or wanted[0] + 1) - 1), max(0, wanted[1] - lhs_low)] if wanted else None
                mapped = map_inputs(assignment.rhs_expression, module['widths'], wanted)
                for rhs in assignment.rhs_signals:
                    lanes = [bits for name, bits in (mapped or []) if name == rhs]
                    rhs_expected = node.get('expected_value') if assignment.rhs_expression.strip() == rhs and assignment.clocking != 'seq' else None
                    add(rhs, 'local_rhs', bits=lanes[0] if len(lanes) == 1 else None,
                        at=max(0, sample_time - 1) if event else sample_time, expected=rhs_expected,
                        evidence=evidence, reason='Data dependency of the current assignment.')
                    deps[-1]['priority'] = 80 if guard is False and self.vcd is not None else 100
                if guard is False and event and event[0] > 0:
                    add(signal, 'previous_state', at=event[0] - 1, bits=node.get('bit_range'),
                        reason='This branch did not update the register; inspect its prior state and other branches.')
            if assignment.kind == 'blocking':
                if guard is True:
                    state[assignment.lhs] = computed
                elif guard is None:
                    state[assignment.lhs] = None
        if len({a.block_id for a in direct}) > 1:
            node['driver_status'] = 'multiple_drivers'
        known_blocks = {a.block_id for a in module['assignments'] if a.lhs == signal}
        for block in module['blocks']:
            if signal not in block.writes or block.id in known_blocks:
                continue
            ref = self.code_ref(module, block)
            candidates.append({'signal': signal, 'hierarchy_path': path, 'driver_block_id': block.id,
                'assignment_id': None, 'assignment': {'start_line': ref['start_line'], 'end_line': ref['end_line']},
                'code_ref': ref, 'classification': 'assignment_target_unresolved', 'priority': 40,
                'reason': 'The process writes this signal, but its exact assignment mapping is unsupported.',
                'guard_result': None, 'rhs_observed_values': {}, 'condition_values': {}, 'event': None,
                'evidence': [], 'missing_evidence': ['assignment_target_mapping'], 'revision': self.revision})
            node.setdefault('missing_evidence', []).append('assignment_target_mapping')
        for number, candidate in enumerate(candidates):
            if candidate['guard_result'] is not True:
                continue
            later = [c for c in candidates[number + 1:] if c['driver_block_id'] == candidate['driver_block_id']
                     and (c['assignment'].get('lhs_expression') == candidate['assignment'].get('lhs_expression')
                          or c['assignment'].get('lhs_expression') == signal)]
            if any(c['guard_result'] is True for c in later):
                candidate.update(classification='overridden_assignment', priority=20,
                                 reason='A later selected assignment in this process overwrites this target.')
            elif any(c['guard_result'] is None for c in later):
                candidate['missing_evidence'].append('later_assignment_guard')
        # Child outputs driving a parent signal.
        for inst in module['instances']:
            child_path = '.'.join(p for p in (path, inst['name']) if p)
            for conn in self.index.connections(node['module'], inst):
                if signal not in conn['references'] or conn['direction'] not in {'output', 'inout', 'unknown'}:
                    continue
                mapping = {**conn, 'mapping_direction': 'parent_to_child', 'parent_module': node['module'],
                    'child_module': inst['module_ref'], 'child_port': conn['p'], 'instance_name': inst['name'],
                    'hierarchy_path': child_path, 'source_path': module['source_path'], 'instance_path': module['source_path'],
                    'connection_expression': conn['x'], 'width': conn['width']}
                mappings.append(mapping)
                if conn['resolution_status'] != 'resolved' or child_path not in self.index.hierarchy:
                    node.setdefault('missing_evidence', []).append('unresolved_instance_connection')
                    continue
                lanes = segments(conn['x'], module['widths'])
                ranges, offset = [], 0
                if lanes:
                    for name, high, low in lanes:
                        if name == signal:
                            wh, wl = node.get('bit_range') or [high, low]
                            a, b = min(wh, high), max(wl, low)
                            if a >= b: ranges.append([offset + a - low, offset + b - low])
                        offset += high - low + 1
                # Non-wiring output expressions cannot be inverted safely.
                if lanes is None:
                    node.setdefault('missing_evidence', []).append('output_connection_bit_mapping')
                    continue
                for bits in ranges:
                    add(conn['p'], 'child_output_boundary', owner=inst['module_ref'], scope=child_path, bits=bits,
                        reason=f'{signal} is driven through instance {inst["name"]}.{conn["p"]}.')
                    deps[-1]['priority'] = 130
        port = dict(module['ports']).get(signal, {})
        if port.get('dir') in {'input', 'inout'}:
            if path == '':
                node['stop_reason'] = 'external_input'
            else:
                parent_path = path.rsplit('.', 1)[0] if '.' in path else ''
                parent_name = self.index.hierarchy[parent_path]['module']
                parent = self.index.modules[parent_name]
                inst = self.index.hierarchy[path]['instance']
                for conn in self.index.connections(parent_name, inst):
                    if conn['p'] != signal: continue
                    mapping = {**conn, 'mapping_direction': 'child_to_parent', 'parent_module': parent_name,
                               'child_module': node['module'], 'child_port': signal,
                               'connection_expression': conn['x'], 'hierarchy_path': path,
                               'source_path': parent['source_path'], 'instance_name': inst['name']}
                    mappings.append(mapping)
                    if conn['resolution_status'] != 'resolved':
                        node.setdefault('missing_evidence', []).append('unresolved_input_connection')
                        continue
                    inputs = map_inputs(conn['x'], parent['widths'], node.get('bit_range'))
                    if inputs is None:
                        inputs = [(name, None) for name in conn['references']]
                    for name, bits in inputs:
                        add(name, 'parent_input_boundary', owner=parent_name, scope=parent_path, bits=bits,
                            reason=f'Input {signal} is connected from {parent_name}.{conn["x"]}.')
                    if not inputs:
                        node['stop_reason'] = 'constant_or_unconnected_input'
        if not candidates and not deps and 'stop_reason' not in node:
            node['stop_reason'] = 'unresolved_structure' if module['diagnostics'] or node.get('missing_evidence') else 'undriven'
        return deps, candidates, mappings

    @staticmethod
    def _overlaps(expression, wanted, widths):
        lanes = segments(expression, widths)
        return lanes is None or any(max(low, wanted[1]) <= min(high, wanted[0]) for _, high, low in lanes)


class InvestigationStore:
    def __init__(self, root, legacy_root=None):
        self.root = Path(root)
        self.legacy_root = Path(legacy_root) if legacy_root is not None else None

    def write(self, data):
        identifier = data['investigation_id']
        if not re.fullmatch(r'investigation_[a-f0-9]{16}', identifier):
            raise ValueError('Invalid investigation ID')
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f'{identifier}.json'
        if path.is_symlink():
            raise ValueError('Investigation cannot be a symlink')
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(data, ensure_ascii=False, default=lambda v: asdict(v) if isinstance(v, Value) else str(v)))
        temporary.chmod(0o600)
        temporary.replace(path)

    def save_trace(self, result, investigation_id=None):
        if result.get('status') not in {'ok', 'static_only'}: return result
        revision = result['revision']
        previous = self.read(investigation_id) if investigation_id else None
        if previous and previous.get('status') == 'not_found':
            return {'status': 'investigation_not_found'}
        if previous and previous.get('revision') != revision:
            return {'status': 'stale_investigation', 'revision': revision, 'investigation_revision': previous.get('revision')}
        identifier = investigation_id or 'investigation_' + uuid.uuid4().hex[:16]
        result['investigation_id'] = identifier
        for frontier in result.get('frontier', []):
            if 'recommended_call' in frontier:
                frontier['recommended_call']['args']['investigation_id'] = identifier
        data = previous or {'schema_version': 1, 'investigation_id': identifier, 'revision': revision,
                            'nodes': [], 'edges': [], 'candidates': [], 'frontier': [], 'roots': [], 'agent_hypotheses': []}
        for key, source in [('nodes', 'nodes'), ('edges', 'edges'), ('candidates', 'all_candidates'), ('frontier', 'frontier')]:
            combined = [*data[key], *result.get(source, [])]
            data[key] = list({item.get('node_id') if key in {'nodes', 'frontier'} else identity(item): item for item in combined}.values())
        visited = {n['node_id'] for n in data['nodes']}
        data['frontier'] = [n for n in data['frontier'] if n['node_id'] not in visited]
        data['roots'].append({'module': result['module'], 'signal': result['signal'],
                              'hierarchy_path': result['hierarchy_path'], 'time': result['time']})
        self.write(data)
        result['investigation_id'] = identifier
        for frontier in result.get('next_frontier', []):
            frontier['recommended_call']['args']['investigation_id'] = identifier
        for call in result.get('recommended_next_calls', []):
            if call['tool'] == 'trace_signal_cause': call['args']['investigation_id'] = identifier
        result.pop('all_candidates', None)
        return result

    def read(self, identifier):
        if not identifier or not re.fullmatch(r'investigation_[a-f0-9]{16}', identifier):
            return {'status': 'not_found'}
        path = self.root / f'{identifier}.json'
        if not path.exists() and self.legacy_root is not None:
            return InvestigationStore(self.legacy_root).read(identifier)
        if path.is_symlink() or not path.is_file(): return {'status': 'not_found'}
        try:
            value = json.loads(path.read_text())
            if value.get('schema_version') != 1:
                return {'status': 'not_found'}
            value.setdefault('agent_hypotheses', [])
            value.setdefault('observation_ids', [])
            return value
        except (ValueError, OSError):
            return {'status': 'not_found'}

    def page(self, identifier, offset=0, limit=100):
        data = self.read(identifier)
        if data.get('status') == 'not_found': return data
        offset, limit = max(0, int(offset)), max(1, min(int(limit), 200))
        collections = ('nodes', 'edges', 'candidates', 'frontier', 'agent_hypotheses', 'observation_ids')
        result = {k: v for k, v in data.items() if k not in collections}
        result.update(status='ok', offset=offset, limit=limit, totals={})
        for key in collections:
            result[key] = data[key][offset:offset + limit]
            result['totals'][key] = len(data[key])
        return result
