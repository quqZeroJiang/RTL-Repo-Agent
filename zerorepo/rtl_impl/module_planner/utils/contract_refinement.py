"""Incremental, code-independent contract refinement with durable item acceptance."""
from __future__ import annotations

import json
import re
import copy
from collections import Counter

from ..schemas.generation_contracts import (
    BehaviorRelation, ChildPortConnection, ContractAssumption, RefinementIssue, RefinementWorkState, SymbolBinding,
)
from .artifact_store import atomic_write_json
from .contract_analysis import base_signal, bit_interval, covers, sized_literal
from .stage5_sources import task_prompt_context
from .contract_behavior import _width, relation_issues, permutation_expression
from .contract_harness import ContractHarness
from .local_repair import fingerprint

BINDING_INSTRUCTIONS = """Refine generation contracts BEFORE reading any candidate implementation.
First establish shared bindings only. Return {"symbols":[SymbolBinding...],
"connections":[{"module":"child module","port":"child port","task_id":"instance task ID","signal":"bound signal or constant slice","instance":"RTL instance name"}],
"tasks":[{"task_id":"exact existing ID","binding_complete":true,"unresolved":[]}]}.
Keep all frozen ports unchanged. Ports are declared by the module skeleton, never by a fragment.
For each internal signal give name,width,direction='internal',meaning,declaration_owner,
driver_owner,consumers,state_id,logical_value,origin,source_refs. Owners/consumers MUST be
exact task IDs from INPUT. Use an empty state_id for computed next values; only persistent
storage binds state_id. Respect planned commit/reset owners. A task may declare a signal
without driving it. Specify all consumers. Do not bind helper function locals as module signals.
No expressions or relations in this phase. Task binding_complete asserts your list is exhaustive;
the program computes completeness. List unresolved names/reasons rather than guessing.
Accepted entries are read-only. Return only corrections/additions for unresolved entries,
but repeat a task confirmation when its binding table is now exhaustive.
Account for EVERY supplied child port in connections, including control outputs and
their downstream consumers. A child output's driver_owner is the instance task.
For packed matrices supply layout {rows,columns,element_bits,order:row_major|column_major,
first_element:msb|lsb,source_refs,evidence:[{block_id,quote}]}. Preserve the specification's
layout through bytewise operations. Do not treat a column-major word as a row.
Full original context paragraphs Gxxxx are supplied for constraints local retrieval omitted.
Different internal layouts require explicit conversion requirements, never an implicit transpose.
"""
RELATION_INSTRUCTIONS = """Refine behavior for ONE task BEFORE reading any candidate RTL.
Return {"obligations":[{"obligation_id":"one supplied primary ID",
"relations":[{"key":1,"kind":"combinational|state_update|invariant","target":"bound signal or slice",
"expression":"restricted SV expression","guard":"1'b1","applies_when":"1'b1","source_refs":["S001"],
"evidence":[{"block_id":"S001","quote":"exact supporting substring"}],"assumptions":[]}],
"unverified_reason":"reason if not expressible"}],"assumptions":[]}.
Process each supplied primary obligation; supporting obligations cannot be claimed here.
key is a stable positive integer within an obligation; IDs and ownership are assigned by the program.
Use only frozen bound names, sized constants, operators, constant slices, concatenations and
ternaries. No calls, loops or statements. No tautologies. Encode only behavior supported by
provided original specification. Evidence quotes must support the expression, not just name it.
For state_update explicitly give clock,edge,reset_kind. For synchronous/asynchronous reset
also give reset,reset_active (integer 0 or 1),reset_value. All values are sampled before the
active edge; false guard means hold. Encode specified priorities in the expression; omit
unspecified temporal facts. invariant has an empty target and a boolean expression.
Explicitly give applies_when for EVERY state_update. applies_when=false makes NO claim
for this obligation; guard=false requires hold ONLY when applies_when=true. A reset-only
obligation uses applies_when=reset-active, guard=1; a load-only obligation uses the actual
load condition AND reset-inactive as applies_when, guard=1. Hold uses applies_when=the
specified idle/no-update condition, guard=0. Do not claim hold while another obligation
updates the register. Alternatively give one complete priority expression, with evidence
for ALL branches. Do not invent control priorities or add an unmentioned OR condition.
For cyclic packed matrix wiring use permutation={source,axis:rows|columns,offsets:[...]},
target the WHOLE output vector, and omit expression (the program derives it from fixed
layouts). Supply one left-rotation offset per row/column, grounded in the primary quote.
Layout source refs from the participating fixed bindings are also visible and may be cited
in addition to primary sources. Never infer contiguous rows from vector word boundaries.
An assumption has id,description,expression,provider_task_id,provider_relation_id,external,
source_refs,evidence. Assumptions must be grounded; never assume away a requirement.
Accepted entries are read-only. Return ONLY unresolved entries/corrections. A rejected
relation must keep its key. Omitted/unsupported obligations remain unverified, never passed.
"""


def issue(code, path, message, actual=None, allowed=None, refs=()):
    return RefinementIssue(code=code, path=path, message=message, actual=actual,
                           allowed=allowed, source_refs=list(refs))


def list_field(payload, name, issues, prefix=""):
    value = payload.get(name, [])
    if not isinstance(value, list):
        issues.append(issue("structure", prefix + name, "Expected a list", value))
        return []
    return value


def refinement_reading_view(context):
    """Remove only exact duplicates of authoritative task metadata.

    The full input still determines the work/cache identity. All evidence and
    unique skeleton decisions stay visible; this only avoids repeating the
    same state/obligation objects in skeleton and task tables on every repair.
    """
    view = copy.deepcopy(context)
    skeleton = view.get('skeleton')
    if isinstance(skeleton, dict):
        tasks = view.get('tasks', [])
        for group, task_field, identity in [('state_objects','state_objects','state_id'),
                                             ('behavioral_obligations','obligations','obligation_id')]:
            known = {fingerprint(item) for task in tasks for item in task.get('planning', {}).get(task_field, [])}
            original = skeleton.get(group)
            if isinstance(original, list):
                skeleton[group] = [({f'{identity}_ref': item[identity], 'defined_in':f'tasks[*].planning.{task_field}'}
                                    if isinstance(item, dict) and identity in item and fingerprint(item) in known else item)
                                   for item in original]
    # actual values are already in pending/accepted; retain one copy with a pointer.
    for problem in view.get('issues', []):
        actual = problem.get('actual')
        if isinstance(actual, dict) and isinstance(actual.get('name'), str) and actual['name'] in view.get('unresolved', {}).get('symbols', {}):
            name = actual['name']
            if actual == view['unresolved']['symbols'][name]:
                problem['actual'] = {'defined_in':f'unresolved.symbols.{name}'}
    view['reference_rules'] = ('Submit source_refs using specification block IDs Sxxx/Gxxxx; EV IDs only locate '
        'inherited reading evidence and are not specification block IDs. Skeleton *_ref objects repeat exact '
        'definitions already present in tasks. Child INPUT connections may use explicit width-matched two-state '
        'sized literals; these are real proposed RTL connections, never substitutes for missing child implementations. '
        'No authoritative requirements or source quotes were removed.')
    return view


def run_work(client, root, module, name, inputs, instructions, epoch, consume, *, compatible_inputs=()):
    """Three durable turns per input/epoch; a crash replays the same inflight turn."""
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    key = fingerprint({"inputs": inputs, "instructions": instructions, "work_version": 1})
    directory = ArtifactLayout(root).contract_refinement(module) / name
    path = directory / f"{key}.json"
    current_key = key
    for previous in compatible_inputs if not path.exists() else ():
        # Only a computed coverage flag may differ. Requirements, symbols,
        # ownership, sources and temporal fields must be exactly identical.
        def without_coverage(value):
            value = copy.deepcopy(value)
            value.get('task', {}).pop('binding_complete', None)
            return value
        if without_coverage(previous) != without_coverage(inputs):
            raise ValueError('Incompatible refinement inputs cannot share accepted entries or budget')
        previous_key = fingerprint({"inputs":previous,"instructions":instructions,"work_version":1})
        previous_path = directory / f"{previous_key}.json"
        if previous_path.is_file():
            key, path = previous_key, previous_path
            break
    try:
        raw = json.loads(path.read_text())
        checksum = raw.pop("state_fingerprint")
        if checksum != fingerprint(raw):
            raise ValueError("Refinement state checksum mismatch")
        state = RefinementWorkState.model_validate(raw)
        if state.input_fingerprint != key:
            raise ValueError("Refinement input mismatch")
    except (OSError, ValueError, KeyError) as exc:
        if path.exists():
            raise ValueError(f"Refinement recovery state invalid; budget was not reset: {path}") from exc
        state = RefinementWorkState(input_fingerprint=key, retry_epoch=epoch,
                                    source_fingerprint=inputs.get("source_fingerprint", ""))
    if not state.source_fingerprint:
        state.source_fingerprint = inputs.get("source_fingerprint", "")
    if key != current_key and not any(e.get('coverage_only_input') == current_key for e in state.events):
        state.events.append({'coverage_only_input':current_key, 'reused_input':key,
                             'reason':'Only task.binding_complete changed; semantic inputs and cumulative budget retained'})
    if epoch > state.retry_epoch and (state.issues or not state.finished):
        state.retry_epoch = epoch
        state.attempts = state.no_progress = 0
        state.finished = state.inflight = False
    def save():
        payload = state.model_dump()
        atomic_write_json(path, {**payload, "state_fingerprint": fingerprint(payload)})
    save()
    rejected_connections = [i.actual for i in state.issues if i.code == 'child_connection' and isinstance(i.actual, dict)]
    if (state.pending.get('symbols') or rejected_connections) and not state.finished and name == 'bindings':
        # Revalidate stored complete candidates locally, without a model call or
        # a fresh repair budget. This also restores semantic diagnostics after
        # a transport/prompt-budget error; never validate partial streamed text.
        consume({'symbols':list(state.pending.get('symbols', {}).values()),
                 'connections':rejected_connections}, state)
        state.events.append({'status':'pending_revalidated', 'attempt':state.total_attempts})
        if not state.issues:
            state.finished, state.inflight = True, False
        save()
    while not state.finished and (state.inflight or state.attempts < 3) and state.no_progress < 2:
        before = fingerprint(state.accepted)
        if not state.inflight:
            state.attempts += 1
            state.total_attempts += 1
            state.inflight = True
            save()
        context = refinement_reading_view({**inputs, "accepted_read_only": state.accepted,
                   "unresolved": state.pending, "issues": [i.model_dump() for i in state.issues],
                   "retry_epoch": state.retry_epoch, "turn": state.attempts})
        harness = ContractHarness(client, root, module=module,
                                  stage=f"stage5_refine_{name}", max_repairs=0)
        try:
            payload = harness.run(instructions=instructions, context=context,
                                  validate=lambda value: value if isinstance(value, dict) else _bad_payload())
            consume(payload, state)
            event = {"attempt": state.total_attempts, "status": "processed"}
        except Exception as exc:
            state.issues = [i for i in state.issues if i.code != 'request_or_payload'] + [
                issue("request_or_payload", "$", f"{type(exc).__name__}: {exc}")]
            event = {"attempt": state.total_attempts, "status": "error", "error": str(exc)}
        state.inflight = False
        state.no_progress = state.no_progress + 1 if before == fingerprint(state.accepted) else 0
        state.finished = not state.issues
        state.events.append(event)
        save()
    return state


def _bad_payload():
    raise ValueError("Expected a JSON object")


def consume_bindings(payload, state, bundle, specs=None):
    ports = {s.name: s for s in bundle.symbols if s.direction != "internal"}
    tasks = {t.task_id: t for t in bundle.tasks}
    states = {s.state_id for t in bundle.tasks for s in t.planning.state_objects}
    pending = dict(state.pending)
    candidates = dict(state.accepted.get("symbols", {}))
    candidates.update(pending.get("symbols", {}))
    issues = []
    proposed = payload.get("symbols", [])
    if not isinstance(proposed, list):
        raise ValueError("symbols must be a list")
    duplicates = set()
    seen = set()
    for index, raw in enumerate(proposed):
        name = raw.get("name") if isinstance(raw, dict) else None
        if not isinstance(name, str) or not name:
            issues.append(issue("symbol", f"symbols[{index}]", "Explicit symbol name required", raw))
            continue
        if name in seen:
            duplicates.add(name)
        seen.add(name)
        if name in ports and raw.get('declaration_owner'):
            # Declaration authority is deterministic, not an implementation
            # ownership choice. Never grant fragments permission over ports.
            state.events.append({'normalization':'port_declaration_owner', 'symbol':name,
                                 'from':raw['declaration_owner'], 'to':''})
            raw = {**raw, 'declaration_owner':''}
        old = state.accepted.get("symbols", {}).get(name)
        if old is not None and raw != old:
            # Frozen ports may be restated without default-valued fields.
            try:
                same = SymbolBinding.model_validate(raw).model_dump() == old
            except ValueError:
                same = False
            if not same:
                issues.append(issue("accepted_read_only", f"symbols.{name}", "Accepted binding is frozen", raw, old))
                continue
        candidates[name] = raw
    accepted, rejected = {}, {}
    for name, raw in candidates.items():
        try:
            if name in duplicates:
                raise ValueError("Duplicate symbol proposals must be coordinated together")
            if not {"name", "width", "direction"} <= set(raw):
                raise ValueError("Explicit name, width and direction required")
            raw = dict(raw)
            if isinstance(raw.get("width"), int) and not isinstance(raw["width"], bool) and raw["width"] > 0:
                raw["width"] = str(raw["width"])
            s = SymbolBinding.model_validate(raw)
            if s.layout:
                layout = s.layout
                if _width(s.width) != layout.rows * layout.columns * layout.element_bits:
                    raise ValueError("Packed layout shape disagrees with the bound width")
                source_blocks = {b['block_id']: b['text'] for b in (specs or {}).get('blocks', []) + (specs or {}).get('context_blocks', [])}
                _evidence(layout.model_dump(), set(source_blocks), source_blocks)
            if not re.fullmatch(r"[A-Za-z_][\w$]*", s.name):
                raise ValueError("Invalid RTL identifier")
            if name in ports:
                port = ports[name]
                if s.direction != port.direction or not (s.width == port.width or (
                        _width(s.width) is not None and _width(s.width) == _width(port.width))):
                    raise ValueError("Frozen interface drift")
                s.width = port.width
                s.origin = port.origin
                if s.declaration_owner:
                    raise ValueError("Port declarations belong to the skeleton; declaration_owner must be empty")
            elif s.direction != "internal":
                raise ValueError("Cannot introduce a new interface port")
            if {s.declaration_owner, s.driver_owner, *s.consumers} - set(tasks) - {""}:
                raise ValueError("Unknown owner/consumer; use exact task IDs")
            if s.direction == "output" and not s.driver_owner:
                raise ValueError("Output driver unresolved")
            if s.direction == "input" and s.driver_owner:
                raise ValueError("Input cannot be driven by a fragment")
            if s.direction == "internal" and (not s.declaration_owner or not s.driver_owner):
                raise ValueError("Internal shared values require declaration and driver owners")
            if s.state_id:
                if s.state_id not in states:
                    raise ValueError("Unknown persistent state")
                owner = tasks.get(s.driver_owner)
                permitted = {a.state_id for a in owner.planning.state_accesses if a.role == "commit"} if owner else set()
                local_committers = {t.task_id for t in bundle.tasks if any(
                    a.state_id == s.state_id and a.role == "commit" for a in t.planning.state_accesses)}
                external_input = s.direction == "input" and not local_committers
                if not external_input and s.state_id not in permitted:
                    raise ValueError("Persistent state driver must be its planned commit owner")
                for consumer in s.consumers:
                    reads = {a.state_id for a in tasks[consumer].planning.state_accesses
                             if a.role in {"read", "compute_next", "commit", "hold"}}
                    if s.state_id not in reads:
                        raise ValueError(f"Consumer {consumer} lacks planned access to {s.state_id}")
            accepted[name] = s.model_dump()
        except (ValueError, TypeError) as exc:
            rejected[name] = raw
            issues.append(issue("binding", f"symbols.{name}", str(exc), raw, sorted(tasks)))
    # Conflicting duplicate proposals are all rejected; an accepted binding cannot be overwritten.
    confirmations = dict(state.accepted.get("tasks", {}))
    for raw in list_field(payload, "tasks", issues):
        if (not isinstance(raw, dict) or not isinstance(raw.get("task_id"), str)
                or raw["task_id"] not in tasks):
            issues.append(issue("task", "tasks", "Use an exact existing task ID", raw, sorted(tasks)))
            continue
        tid = raw["task_id"]
        if set(raw) - {"task_id", "binding_complete", "unresolved", "may_write", "may_declare"}:
            issues.append(issue("authority", f"tasks.{tid}", "Task cannot alter planning metadata", raw))
            continue
        malformed = [key for key in ("may_write", "may_declare", "unresolved")
                     if key in raw and (not isinstance(raw[key], list)
                        or any(not isinstance(value, str) for value in raw[key]))]
        if malformed:
            issues.append(issue("structure", f"tasks.{tid}", "Expected lists of strings", raw, malformed))
            continue
        # Accept old permission lists only when they agree with the ownership table.
        bad = [n for n in raw.get("may_declare", []) if base_signal(n) in ports]
        if bad:
            issues.append(issue("port_declaration", f"tasks.{tid}.may_declare", "Ports are declared by skeleton", bad, []))
            continue
        confirms = raw.get("binding_complete") is True and not raw.get("unresolved")
        if confirmations.get(tid, {}).get("binding_complete") and not confirms:
            issues.append(issue("accepted_read_only", f"tasks.{tid}", "Accepted exhaustive task confirmation is frozen", raw))
            continue
        confirmations[tid] = {"task_id": tid, "binding_complete": confirms,
                              "unresolved": raw.get("unresolved", [])}
    for tid in tasks:
        if not confirmations.get(tid, {}).get("binding_complete"):
            issues.append(issue("incomplete_task", f"tasks.{tid}", "Confirm exhaustive bindings or list unresolved values"))
    # A missing output driver is a binding gap, even when every task self-reports complete.
    for name, port in ports.items():
        if name not in accepted and name not in rejected and port.direction != "output":
            accepted[name] = port.model_dump()
        if port.direction == "output" and not accepted.get(name, {}).get("driver_owner"):
            issues.append(issue("output_driver", f"symbols.{name}", "Output driver unresolved"))
    connections = dict(state.accepted.get("connections", {}))
    child_ports = {(c['module'], p['name']): p for c in bundle.child_interfaces for p in c['ports']}
    for raw in list_field(payload, "connections", issues):
        try:
            c = ChildPortConnection.model_validate(raw)
            key = f"{c.module}.{c.port}::{c.task_id}::{c.instance}"
            port = child_ports.get((c.module, c.port))
            symbol = accepted.get(base_signal(c.signal))
            literal = sized_literal(c.signal)
            if not port or c.task_id not in tasks or (not symbol and literal is None):
                raise ValueError("Connection needs a known child port, task and accepted whole signal")
            if literal is not None:
                if port['direction'] != 'input' or literal[0] != _width(str(port['width'])):
                    raise ValueError("Only input ports accept sized constants with exactly matching width")
                if key in connections and connections[key] != c.model_dump():
                    raise ValueError("Accepted child connection is frozen")
                connections[key] = c.model_dump()
                continue
            if not re.fullmatch(r'[A-Za-z_][\w$]*(?:\[\d+(?::\d+)?\])?', c.signal):
                raise ValueError("Connection must be a bound signal or constant slice")
            interval = bit_interval(c.signal)
            width = interval[1]-interval[0]+1 if interval else _width(symbol['width'])
            if width is None or _width(str(port['width'])) != width:
                raise ValueError("Child connection width differs from the bound signal")
            if port['direction'] == 'output' and symbol['driver_owner'] != c.task_id:
                raise ValueError("Child output must be owned by its instance task")
            if port['direction'] == 'input' and c.task_id not in symbol['consumers']:
                raise ValueError("Child input instance task must appear in bound consumers")
            if key in connections and connections[key] != c.model_dump():
                raise ValueError("Accepted child connection is frozen")
            connections[key] = c.model_dump()
        except (ValueError, TypeError) as exc:
            issues.append(issue("child_connection", "connections", str(exc), raw))
    for module, port in child_ports:
        if not any(c['module'] == module and c['port'] == port for c in connections.values()):
            issues.append(issue("missing_child_connection", f"connections.{module}.{port}", "Child port has no fixed binding"))
    state.accepted = {"symbols": accepted, "tasks": confirmations, "connections": connections}
    state.pending = {"symbols": rejected}
    state.issues = issues


def apply_bindings(bundle, state):
    symbols = {s.name: s for s in bundle.symbols}
    symbols.update({n: SymbolBinding.model_validate(s) for n, s in state.accepted.get("symbols", {}).items()})
    bundle.symbols = list(symbols.values())
    bundle.connections = [ChildPortConnection.model_validate(c) for c in state.accepted.get("connections", {}).values()]
    by_task = state.accepted.get("tasks", {})
    bound = {s.state_id for s in bundle.symbols if s.state_id}
    def affects(problem, task_id):
        if problem.code == "accepted_read_only":
            return False  # The accepted table did not change.
        if problem.path.startswith("tasks."):
            return problem.path == f"tasks.{task_id}" or problem.path.startswith(f"tasks.{task_id}.")
        raw = problem.actual if isinstance(problem.actual, dict) else {}
        if problem.path.startswith("symbols."):
            name = problem.path[len("symbols."):]
            raw = state.pending.get("symbols", {}).get(name, raw)
            if not raw:
                raw = state.accepted.get("symbols", {}).get(name, {})
        owners = {raw.get(k) for k in ("declaration_owner", "driver_owner") if isinstance(raw, dict) and isinstance(raw.get(k), str)}
        consumers = raw.get("consumers", []) if isinstance(raw, dict) else []
        if isinstance(consumers, list):
            owners.update(c for c in consumers if isinstance(c, str))
        known = owners & set(by_task)
        # An ownerless gap remains module-wide; a localized defect only affects
        # its owners/consumers. Diagnostic allowed-values list every task and
        # must never be mistaken for actual dependency evidence.
        return not known or task_id in known
    for task in bundle.tasks:
        task.may_declare = [s.name for s in bundle.symbols if s.direction == "internal" and s.declaration_owner == task.task_id]
        task.may_write = [s.name for s in bundle.symbols if s.direction != "input" and s.driver_owner == task.task_id]
        relevant = [i for i in state.issues if affects(i, task.task_id)]
        required_states = {a.state_id for a in task.planning.state_accesses}
        task.binding_complete = bool(by_task.get(task.task_id, {}).get("binding_complete")) and not relevant and required_states <= bound


def _evidence(raw, legal, blocks):
    refs = raw.get("source_refs", [])
    if not refs or set(refs) - set(legal):
        raise ValueError(f"source_refs must select visible specification block IDs (not EV reading IDs); invalid: {sorted(set(refs)-set(legal))}")
    quotes = raw.get("evidence", [])
    for ref in refs:
        if not any(e.get("block_id") == ref and isinstance(e.get("quote"), str)
                   and e["quote"].strip() and source_quote(e['quote'], blocks[ref]) is not None for e in quotes if isinstance(e, dict)):
            raise ValueError(f"Exact supporting quote required for {ref}")


def source_quote(quote, text):
    """Find the original span, allowing only whitespace representation changes."""
    pattern = r'\s+'.join(re.escape(part) for part in re.split(r'\s+', quote.strip()))
    match = re.search(pattern, text) if pattern else None
    return match.group(0) if match else None


def consume_relations(payload, state, bundle, task, plan_task, specs):
    blocks = {b["block_id"]: b["text"] for b in specs.get("blocks", [])}
    legal = set(plan_task.spec_refs) & set(blocks)
    # Extra context is only usable through an explicitly grounded fixed layout;
    # it does not grant a task ownership of unrelated obligations.
    context = {b['block_id']: b['text'] for b in specs.get('context_blocks', [])}
    blocks.update(context)
    obligation_refs = {}
    for obligation in task.planning.obligations:
        if obligation.obligation_id in task.obligation_ids:
            quotes = [re.sub(r"\s+", " ", e.quote).strip() for e in obligation.source_refs]
            obligation_refs[obligation.obligation_id] = {ref for ref in legal if any(
                q and (q in re.sub(r"\s+", " ", blocks[ref]) or re.sub(r"\s+", " ", blocks[ref]).strip() in q)
                for q in quotes)}
    issues = []
    relations = dict(state.accepted.get("relations", {}))
    assumptions = dict(state.accepted.get("assumptions", {}))
    pending = dict(state.pending.get("relations", {}))
    entries = list_field(payload, "obligations", issues)
    # Replay adapter for historical whole-module responses. Ownership is still validated.
    if "tasks" in payload:
        legacy = next((t for t in payload["tasks"] if t.get("task_id") == task.task_id), {})
        entries = [{"obligation_id": o, "relations": [r for r in legacy.get("relations", []) if r.get("obligation_id") == o]}
                   for o in task.obligation_ids]
        payload = {"obligations": entries, "assumptions": legacy.get("assumptions", [])}
    unverified = dict(state.accepted.get("unverified", {}))
    proposal_counts = Counter()
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("obligation_id"), str) and isinstance(entry.get("relations", []), list):
            for index, raw in enumerate(entry.get("relations", []), 1):
                if isinstance(raw, dict) and isinstance(raw.get("key", index), int):
                    proposal_counts[(entry["obligation_id"], raw.get("key", index))] += 1
    for raw in list_field(payload, "assumptions", issues):
        try:
            if not isinstance(raw, dict):
                raise ValueError("Expected an assumption object")
            _evidence(raw, legal, blocks)
            data = {k: v for k, v in raw.items() if k != "evidence"}
            a = ContractAssumption.model_validate(data)
            if not a.id.startswith(task.task_id + "::"):
                raise ValueError("Assumption ID must be task-namespaced")
            if a.provider_task_id and a.provider_task_id not in {t.task_id for t in bundle.tasks}:
                raise ValueError("Unknown assumption provider")
            if a.id in assumptions and assumptions[a.id] != a.model_dump():
                raise ValueError("Accepted assumption is frozen")
            assumptions[a.id] = a.model_dump()
        except (ValueError, TypeError) as exc:
            issues.append(issue("assumption", "assumptions", str(exc), raw, sorted(legal)))
    for entry in entries:
        if not isinstance(entry, dict):
            issues.append(issue("obligation", "obligations", "Expected an obligation object", entry))
            continue
        oid = entry.get("obligation_id")
        if oid not in task.obligation_ids:
            issues.append(issue("obligation_owner", "obligations", "Only supplied primary obligations are legal", oid, task.obligation_ids))
            continue
        if entry.get("unverified_reason") and not entry.get("relations"):
            unverified[oid] = entry["unverified_reason"]
            pending = {rid: r for rid, r in pending.items() if r["obligation_id"] != oid}
        for index, raw in enumerate(list_field(entry, "relations", issues, f"obligations.{oid}."), 1):
            if not isinstance(raw, dict):
                rid = f"{task.task_id}::{oid}::{index}"
                pending[rid] = {"obligation_id": oid, "relation": raw}
                issues.append(issue("relation", f"obligations.{oid}.relations.{index}", "Expected a relation object", raw))
                continue
            local = raw.get("key", index)
            rid = f"{task.task_id}::{oid}::{local}"
            try:
                if not isinstance(local, int) or isinstance(local, bool) or local < 1:
                    raise ValueError("Relation key must be a stable positive integer")
                if proposal_counts[(oid, local)] > 1:
                    raise ValueError("Duplicate relation keys must be coordinated together")
                relevant = set(obligation_refs.get(oid, legal))
                from .contract_behavior import expression_names
                names = expression_names(str(raw.get('expression', ''))) | {base_signal(raw.get('target', ''))}
                if isinstance(raw.get('permutation'), dict):
                    names.add(raw['permutation'].get('source', ''))
                layout_refs = {ref for s in bundle.symbols if s.name in names and s.layout for ref in s.layout.source_refs}
                primary = relevant & set(raw.get('source_refs', []))
                if not primary:
                    raise ValueError("At least one primary-obligation source is required")
                relevant |= layout_refs
                _evidence(raw, relevant, blocks)
                data = {k: v for k, v in raw.items() if k not in {"id", "obligation_id", "key", "evidence"}}
                data.update(id=rid, obligation_id=oid)
                if data.get("reset_active") in {"1'b0", "1'b1"}:
                    old = data["reset_active"]
                    data["reset_active"] = int(old[-1])
                    state.events.append({"normalization": "reset_active", "relation": rid, "from": old, "to": data["reset_active"]})
                if data.get("kind") == "state_update":
                    fields = {"clock", "edge", "reset_kind", "applies_when"}
                    if data.get("reset_kind") in {"synchronous", "asynchronous"}:
                        fields |= {"reset", "reset_active", "reset_value"}
                    if not fields <= set(data):
                        raise ValueError(f"Explicit clock/reset fields required: {sorted(fields)}")
                if data.get('permutation'):
                    probe = BehaviorRelation.model_validate({**data, 'expression': data.get('expression', '')})
                    expression = permutation_expression(probe, bundle)
                    if data.get('expression') and data['expression'] != expression:
                        raise ValueError("Expression disagrees with layout-derived wiring; omit it")
                    data['expression'] = expression
                r = BehaviorRelation.model_validate(data)
                if r.kind == "invariant":
                    from .contract_behavior import expression_names
                    if not expression_names(r.expression):
                        raise ValueError("A constant invariant provides no behavioral evidence")
                if r.kind != "invariant" and not any(covers(p, r.target) for p in task.may_write):
                    raise ValueError("Target outside fixed task write permissions")
                if set(r.assumptions) - set(assumptions):
                    raise ValueError("Unknown or unaccepted assumption")
                relation_issues(r, bundle)
                from .contract_behavior import expression_names
                dependencies = expression_names(r.expression) | expression_names(r.guard) | expression_names(r.applies_when)
                dependencies |= expression_names(r.reset_value) if r.reset_value else set()
                readable = {access.state_id for access in task.planning.state_accesses
                            if access.role in {'read', 'compute_next', 'commit', 'hold'}}
                unauthorized = [symbol.name for symbol in bundle.symbols if symbol.name in dependencies
                                and symbol.state_id and symbol.state_id not in readable]
                if unauthorized:
                    raise ValueError(f"Expected reads state outside fixed task access roles: {sorted(unauthorized)}")
                dependencies |= {base_signal(n) for n in (r.target, r.clock, r.reset) if n}
                unresolved = [s.name for s in bundle.symbols if s.name in dependencies and (
                    s.direction == "output" and not s.driver_owner or
                    s.direction == "internal" and (not s.driver_owner or not s.declaration_owner))]
                if unresolved:
                    raise ValueError(f"Relationship depends on unresolved bindings: {sorted(unresolved)}")
                if rid in relations and relations[rid] != r.model_dump():
                    raise ValueError("Accepted relation is frozen")
                relations[rid] = r.model_dump()
                pending.pop(rid, None)
                unverified.pop(oid, None)
            except (ValueError, TypeError) as exc:
                pending[rid] = {"obligation_id": oid, "relation": raw}
                issues.append(issue("relation", f"obligations.{oid}.relations.{local}", str(exc), raw, sorted(legal), legal))
    # Omitted rejected entries must not disappear from the next repair request.
    for rid, raw in pending.items():
        if not any(i.path.endswith(rid.rsplit('::', 1)[-1]) and raw['obligation_id'] in i.path for i in issues):
            issues.append(issue("pending_relation", rid, "Previously rejected relation still needs correction", raw))
    covered = {r["obligation_id"] for r in relations.values()}
    for oid in task.obligation_ids:
        if oid not in covered and oid not in unverified:
            issues.append(issue("missing_obligation", oid, "Provide a grounded relationship or an explicit unverified_reason"))
    state.accepted = {"relations": relations, "assumptions": assumptions, "unverified": unverified}
    state.pending = {"relations": pending}
    state.issues = issues


def refine_incrementally(client, root, bundle, plan, skeleton, specs, config):
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    from .generation_contracts import load_bundle
    previous = None
    try:
        previous = load_bundle(ArtifactLayout(root).generation_contract_bundle(bundle.module))
        if previous.source_fingerprint != bundle.source_fingerprint:
            previous = None
    except (OSError, ValueError):
        pass
    inputs = {"source_fingerprint": bundle.source_fingerprint,
              "interface": [s.model_dump() for s in bundle.symbols],
              "skeleton": skeleton, "tasks": [t.model_dump() for t in bundle.tasks],
              "specification": specs, "child_interfaces": bundle.child_interfaces,
              "symbol_schema": SymbolBinding.model_json_schema()}
    state = run_work(client, root, bundle.module, "bindings", task_prompt_context(inputs), BINDING_INSTRUCTIONS,
                     config.refinement_retry_epoch, lambda p, s: consume_bindings(p, s, bundle, specs))
    apply_bindings(bundle, state)
    same_symbols = previous is not None and previous.symbols == bundle.symbols
    bundle.diagnostics.extend(f"bindings: {i.path}: {i.message}" for i in state.issues)
    for task in bundle.tasks:
        if not task.obligation_ids:
            continue
        planned = next(t for t in plan.subtasks if t.id == task.task_id)
        inputs = {"source_fingerprint": bundle.source_fingerprint,
                  "task": task.model_dump(), "symbols": [s.model_dump() for s in bundle.symbols],
                  "readable_state_ids": sorted({a.state_id for a in task.planning.state_accesses
                                                if a.role in {'read', 'compute_next', 'commit', 'hold'}}),
                  "primary_obligations": [o.model_dump() for o in task.planning.obligations if o.obligation_id in task.obligation_ids],
                  "specification": {b["block_id"]: b["text"] for b in specs.get("blocks", []) if b["block_id"] in planned.spec_refs},
                  "relation_schema": BehaviorRelation.model_json_schema()}
        layout_refs = {ref for symbol in bundle.symbols if symbol.layout for ref in symbol.layout.source_refs}
        inputs['layout_specification'] = {b['block_id']: b['text'] for b in specs.get('blocks', []) + specs.get('context_blocks', [])
                                          if b['block_id'] in layout_refs}
        for obligation in inputs["primary_obligations"]:
            quotes = [re.sub(r"\s+", " ", e["quote"]).strip() for e in obligation["source_refs"]]
            obligation["allowed_source_refs"] = [ref for ref, text in inputs["specification"].items() if any(
                q and (q in re.sub(r"\s+", " ", text) or re.sub(r"\s+", " ", text).strip() in q) for q in quotes)]
        name = "task_" + fingerprint(task.task_id)[:20]
        compatible = []
        old_task = next((t for t in previous.tasks if t.task_id == task.task_id), None) if same_symbols else None
        if (old_task is not None and old_task.model_dump(exclude={'binding_complete','relations','assumptions'})
                == task.model_dump(exclude={'binding_complete','relations','assumptions'})):
            legacy_inputs = copy.deepcopy(inputs)
            legacy_inputs['task']['binding_complete'] = old_task.binding_complete
            compatible = [task_prompt_context(legacy_inputs)]
        def consume_checked(payload, work, current=task, planned_task=planned):
            from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
            from .contract_expectations import check_expected_consistency
            frozen = dict(work.accepted.get('relations', {}))
            consume_relations(payload, work, bundle, current, planned_task, specs)
            proposals = work.accepted.get('relations', {})
            relations = [BehaviorRelation.model_validate(value) for value in proposals.values()]
            evidence_dir = (ArtifactLayout(root).contract_traces(bundle.module) / 'expected_consistency' / name /
                            fingerprint(proposals))
            conflicts, evidence = check_expected_consistency(bundle, relations, evidence_dir, **config.behavior_options())
            atomic_write_json(evidence_dir / 'report.json', evidence)
            for pair in conflicts:
                for rid in pair:
                    if rid in frozen:
                        continue
                    rejected = proposals.pop(rid, None)
                    if rejected is None:
                        continue
                    raw = {k: v for k, v in rejected.items() if k not in {'id', 'obligation_id'}}
                    raw['key'] = int(rid.rsplit('::', 1)[-1])
                    work.pending.setdefault('relations', {})[rid] = {'obligation_id': rejected['obligation_id'], 'relation': raw}
                    work.issues.append(issue('expected_conflict', rid,
                        'Expected state rules demand different next values under the same pre-edge sample; correct applicability or provide a complete source-grounded priority rule',
                        rejected, pair, rejected['source_refs']))
            work.events.append({'expected_consistency': str(evidence_dir / 'report.json'),
                                'conflicts': conflicts, 'tool_errors': evidence['tool_errors'],
                                'unverified': evidence['unverified']})
        try:
            work = run_work(client, root, bundle.module, name, task_prompt_context(inputs), RELATION_INSTRUCTIONS,
                            config.refinement_retry_epoch,
                            consume_checked, compatible_inputs=compatible)
            task.relations = [BehaviorRelation.model_validate(r) for r in work.accepted.get("relations", {}).values()]
            task.assumptions = [ContractAssumption.model_validate(a) for a in work.accepted.get("assumptions", {}).values()]
            bundle.diagnostics.extend(f"{task.task_id}: {i.path}: {i.message}" for i in work.issues)
            bundle.diagnostics.extend(f"{task.task_id}: {oid}: {why}" for oid, why in work.accepted.get("unverified", {}).items())
            if any(e.get('tool_errors') or e.get('unverified') for e in work.events if 'expected_consistency' in e):
                bundle.diagnostics.append(f"{task.task_id}: some Expected compatibility checks remain unverified; see refinement evidence")
        except Exception as exc:
            bundle.diagnostics.append(f"{task.task_id}: refinement unavailable: {exc}")
    bundle.refinement_status = "complete" if all(t.binding_complete for t in bundle.tasks) else "partial"
    return bundle
