"""Expected/observed contracts, compatibility analysis, and evidence persistence."""
from __future__ import annotations
from zerorepo.rtl_impl.compact_artifacts import read_artifact

import json
import re
import shutil
from pathlib import Path

from ..schemas.generation_contracts import (
    CompositionAction, CompositionPlan,
    ContractCheckItem, ContractCheckReport, ExpectedFragmentContract,
    ModuleContractBundle, SymbolBinding, GenerationContractConfig,
)
from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
from zerorepo.rtl_impl.port_contracts import ansi_module_ports
from .artifact_store import atomic_write_json
from .contract_analysis import analyze_rtl, base_signal, covers, overlaps, support_interfaces, has_combinational_cycle, sized_literal
from .contract_behavior import run_behavior_checks, _width, _replace
from .contract_harness import ContractHarness
from .local_repair import fingerprint


GENERATION_CONTRACT_VERSION = "contract_generation_v3"
CHECKER_VERSION = "contract_checker_v7"


def _seal(bundle):
    bundle.contract_fingerprint = fingerprint(bundle.model_dump(exclude={"contract_fingerprint"}))
    return bundle


def load_bundle(path):
    raw = read_artifact(Path(path))
    expected = raw.get("contract_fingerprint")
    if fingerprint({k: v for k, v in raw.items() if k != "contract_fingerprint"}) != expected:
        raise ValueError("Expected-contract content fingerprint mismatch")
    # Historical artifacts are checked against their serialized schema, without
    # adding new default fields to the old content fingerprint.
    return ModuleContractBundle.model_validate(raw)


def coordinate_expected_consumers(bundle):
    """Close shared read edges implied by accepted Expected, before sealing.

    Consumer edges are implementation coordination. This cannot change a
    driver, a declaration owner, a behavioral expression or planned state role.
    Validate the whole batch before changing any edge.
    """
    from .contract_behavior import expression_names
    tasks = {task.task_id: task for task in bundle.tasks}
    symbols = {symbol.name: symbol for symbol in bundle.symbols}
    additions = []
    for task in bundle.tasks:
        readable = {access.state_id for access in task.planning.state_accesses
                    if access.role in {'read', 'compute_next', 'commit', 'hold'}}
        for relation in task.relations:
            dependencies = set()
            for expression in (relation.expression, relation.guard, relation.applies_when,
                               relation.reset_value, relation.clock, relation.reset):
                dependencies.update(expression_names(expression))
            for name in sorted(dependencies):
                symbol = symbols.get(name)
                if symbol is None:
                    continue  # Unresolved references remain the relation checker's responsibility.
                if symbol.state_id and symbol.state_id not in readable:
                    raise ValueError(f'{task.task_id}: Expected reads unauthorized planned state {symbol.state_id}')
                if (symbol.direction != 'internal' or symbol.state_id
                        or task.task_id in {*symbol.consumers, symbol.driver_owner}):
                    continue
                if symbol.driver_owner not in tasks or symbol.declaration_owner not in tasks:
                    continue  # Never manufacture an owner for an unresolved binding.
                additions.append({'task_id': task.task_id, 'symbol': name,
                    'relation_id': relation.id, 'obligation_id': relation.obligation_id,
                    'source_refs': relation.source_refs,
                    'origin': 'expected_dependency_coordination'})
    if not additions:
        return False
    for evidence in additions:
        symbol = symbols[evidence['symbol']]
        if evidence['task_id'] not in symbol.consumers:
            symbol.consumers.append(evidence['task_id'])
            symbol.consumers.sort()
        if evidence not in bundle.expected_read_bindings:
            bundle.expected_read_bindings.append(evidence)
    bundle.binding_revision += 1
    return True


def _persist_bundle(layout, bundle):
    path = layout.generation_contract_bundle(bundle.module)
    if path.is_file():
        previous = read_artifact(path)
        old = previous.get('contract_fingerprint')
        if old and old != bundle.contract_fingerprint:
            history = layout.contract_refinement(bundle.module) / 'sealed_history' / f'{old}.json'
            if not history.is_file():
                atomic_write_json(history, previous)
    from zerorepo.rtl_impl.compact_artifacts import write_artifact
    write_artifact(path, bundle.model_dump())


def _dependency_hashes(paths):
    pending = [Path(p).resolve() for p in paths]
    hashes = {}
    while pending:
        path = pending.pop()
        if str(path) in hashes:
            continue
        if not path.is_file():
            hashes[str(path)] = None
            continue
        text = path.read_text()
        hashes[str(path)] = fingerprint(text)
        pending.extend((path.parent / name).resolve() for name in re.findall(r'^\s*`include\s+"([^"]+)"', text, re.M))
    return hashes


def validate_shared_renames(bundle, renames, *, extra_names=()):
    from zerorepo.rtl_impl.debug_agent.trace_slicer import _KEYWORDS
    symbols = {s.name: s for s in bundle.symbols}
    if len(set(renames.values())) != len(renames):
        raise ValueError("Shared renaming must be one-to-one")
    occupied = (set(symbols) | set(extra_names)) - set(renames)
    for old, new in renames.items():
        if old not in symbols or symbols[old].direction != "internal":
            raise ValueError("Only bound internal signals can be renamed")
        if not re.fullmatch(r"[A-Za-z_][\w$]*", new) or new in occupied or new in _KEYWORDS:
            raise ValueError(f"Shared rename would capture an existing symbol: {new}")
        probe = analyze_rtl(f"wire {new};")
        if not probe.complete or new not in probe.declarations:
            raise ValueError(f"Shared rename is not a legal RTL identifier: {new}")


def binding_view(layout, bundle):
    """Apply a bijective physical alias map without changing logical requirements."""
    path = layout.composition_plan(bundle.module)
    if not path.is_file():
        return bundle, {}
    plan = CompositionPlan.model_validate(read_artifact(path))
    if plan.contract_fingerprint != bundle.contract_fingerprint:
        raise ValueError("Composition binding belongs to a different expected contract")
    renames = plan.renames
    validate_shared_renames(bundle, renames)
    if not renames:
        return bundle, {}
    physical = bundle.model_copy(deep=True)
    def replace(value):
        return _replace(value, set(), snapshots=renames)
    for symbol in physical.symbols:
        symbol.name = renames.get(symbol.name, symbol.name)
    for connection in physical.connections:
        connection.signal = replace(connection.signal)
    for task in physical.tasks:
        task.may_declare = [replace(name) for name in task.may_declare]
        task.may_write = [replace(name) for name in task.may_write]
        for state in task.planning.state_objects:
            state.clock_domain = renames.get(state.clock_domain, state.clock_domain)
        for assumption in task.assumptions:
            assumption.expression = replace(assumption.expression)
        for relation in task.relations:
            for field in ("target", "expression", "guard", "applies_when", "reset_value"):
                setattr(relation, field, replace(getattr(relation, field)))
            if relation.permutation:
                relation.permutation.source = renames.get(relation.permutation.source, relation.permutation.source)
            relation.clock = renames.get(relation.clock, relation.clock)
            relation.reset = renames.get(relation.reset, relation.reset)
    return physical, renames


def inherited_bundle(module, plan, skeleton, specs):
    frame = skeleton.get("module_frame", "") if isinstance(skeleton, dict) else ""
    blocks = {b["placeholder"]: b for b in skeleton.get("structural_blocks", [])} if isinstance(skeleton, dict) else {}
    kinds = {"decl": "declarations", "meta": "declarations", "comb": "combinational", "seq": "sequential", "helper": "helper", "inst": "instance"}
    tasks = [ExpectedFragmentContract(task_id=t.id, obligation_ids=t.obligation_ids,
        supporting_obligation_ids=t.supporting_obligation_ids, planning=t.task_contract.model_copy(deep=True),
        process_kind=kinds.get(blocks.get(t.target, {}).get("block_kind"), "unknown")) for t in plan.subtasks]
    symbols = [SymbolBinding(name=p.name, width=p.width, direction=p.direction,
        origin="specification") for p in ansi_module_ports(frame)]
    return ModuleContractBundle(module=module, source_fingerprint=fingerprint({
        "policy": GENERATION_CONTRACT_VERSION, "refinement_instructions": REFINE_INSTRUCTIONS,
        "plan": plan, "skeleton": skeleton, "specs": specs,
        "incremental_instructions": _refinement_policy()}),
        symbols=symbols, tasks=tasks,
        child_interfaces=skeleton.get("generation_child_interfaces", []) if isinstance(skeleton, dict) else [])


REFINE_INSTRUCTIONS = """Refine generation contracts BEFORE reading any candidate implementation.
Return JSON with exactly these top-level keys: symbols (list), tasks (list).
Keep every interface symbol with its exact name/direction/width. Add shared internal
symbols and state bindings. A symbol has: name,width,meaning,state_id,logical_value,
declaration_owner,driver_owner,consumers,direction,origin,source_refs.
Task entries have task_id,may_declare,may_write,binding_complete,assumptions,relations.
Use exact existing task IDs for ownership. List signal/constant bit-slice names in permissions.
Only bind specified state objects, respecting the inherited read/compute_next/commit/reset roles.
state_id denotes persistent storage; use logical_value to label a computed next
value rather than binding that combinational wire as persistent storage.
Do not assign state commit to a helper or compute_next task. Separate module writes from
function-local assignments. Specify all shared drivers; declaration ownership is not drive ownership.
Do not change planning obligations, responsibilities, interface, or unspecified facts.
source_refs are relevant spec block IDs. Mark origin specification vs implementation_decision.
An assumption has id,description,expression,provider_task_id,provider_relation_id,external,source_refs.
A relation has id,obligation_id,kind,target,expression,guard,source_refs,assumptions;
state_update relations also have clock,edge,reset,reset_active,reset_kind,reset_value.
Every state_update must explicitly provide clock, edge and reset_kind. For a
synchronous/asynchronous reset, also provide reset, reset_active and reset_value.
Omit the relationship if those facts are unspecified; omission is not "no reset".
kind is combinational, state_update, or invariant. An invariant has an empty target
and a boolean expression that must hold. Only a matching unconditional invariant
can discharge an assumption expression; an ordinary functional output relation cannot.
Use only bound names, sized Verilog constants,
operators, constant slices, concatenation and ternaries; no calls, loops or statements.
For state_update expression/guard, names denote values BEFORE the active edge;
when guard is false the target holds. Encode priority in the expression. Reset
requires explicit specification evidence; never infer it from a port name.
Relations must independently encode inherited primary obligations from the supplied
specification, never tautologies or guesses. Omit unsupported relations, preserving
their obligations as unverified. Use [] where none. Set binding_complete=false if
any shared declaration, write permission, or persistent-state binding remains unresolved.
Complete bindings must also list all consumers of shared internal values.
"""


def _refinement_policy():
    from .contract_refinement import BINDING_INSTRUCTIONS, RELATION_INSTRUCTIONS
    return [BINDING_INSTRUCTIONS, RELATION_INSTRUCTIONS]


def refine_bundle(client, root, module, plan, skeleton, specs, *, reuse_only=False, config=None):
    from .contract_refinement import refine_incrementally
    specs = specification_context(specs)
    bundle = inherited_bundle(module, plan, skeleton, specs)
    layout = ArtifactLayout(root)
    config = config or GenerationContractConfig()
    path = layout.generation_contract_bundle(module)
    if reuse_only:
        saved = load_bundle(path)
        if saved.source_fingerprint != bundle.source_fingerprint:
            raise ValueError("Saved generation contract is stale for current planning sources")
        for work_path in layout.contract_refinement(module).glob("*/*.json"):
            work = read_artifact(work_path)
            if (work.get("schema_version") == "contract_refinement_work_v1"
                    and work.get("source_fingerprint") == bundle.source_fingerprint
                    and config.refinement_retry_epoch > work.get("retry_epoch", 0)
                    and (work.get("issues") or not work.get("finished"))):
                raise ValueError("Explicit refinement retry epoch requires unresolved work")
        if coordinate_expected_consumers(saved):
            _seal(saved)
            _persist_bundle(layout, saved)
        return saved
    if isinstance(skeleton, dict) and skeleton.get("structural_blocks"):
        try:
            bundle = refine_incrementally(client, root, bundle, plan, skeleton, specs,
                                          config)
        except Exception as exc:
            bundle.diagnostics.append(f"Refinement unavailable; inherited partial expectations retained: {exc}")
    else:
        bundle.diagnostics.append("Structured skeleton unavailable; inherited expectations only")
    coordinate_expected_consumers(bundle)
    _seal(bundle)
    _persist_bundle(layout, bundle)
    return bundle


def specification_context(specs):
    """Retain original paragraphs omitted by local retrieval as reference context.

    These are not additional obligations. A relation still needs its primary
    source; layout dependencies may additionally cite a checked binding's source.
    """
    result = dict(specs)
    path = Path(specs.get("source_spec_file") or "")
    if path.is_file():
        result["context_blocks"] = [
            {"block_id": f"G{index:04d}", "text": text, "source_file": str(path)}
            for index, text in enumerate(re.split(r"\n\s*\n", path.read_text()), 1) if text.strip()]
    return result


def check_observed(bundle, observed, *, task_id=None, phase="fragment"):
    report = ContractCheckReport(module=bundle.module, phase=phase,
        code_fingerprint=observed.code_fingerprint, contract_fingerprint=bundle.contract_fingerprint,
        checker_version=CHECKER_VERSION)
    def add(id, status, message, **kw):
        if "source_refs" not in kw:
            source_tasks = [t for t in bundle.tasks if not task_id or t.task_id == task_id]
            obligations = [o for t in source_tasks for o in t.planning.obligations
                           if not kw.get("obligation_id") or o.obligation_id == kw["obligation_id"]]
            kw["source_refs"] = sorted({f"{r.source_file}:{r.start_line}:{r.end_line}" for o in obligations for r in o.source_refs})
        report.items.append(ContractCheckItem(id=id, status=status, method="static", message=message,
                                            task_id=task_id or "", **kw))
    add("ast_coverage", "pass" if observed.complete else "unknown",
        "Complete supported AST" if observed.complete else "; ".join(observed.diagnostics))
    tasks = [t for t in bundle.tasks if t.task_id == task_id] if task_id else bundle.tasks
    bindings = {s.name: s for s in bundle.symbols}
    state_objects = {s.state_id: s for t in tasks for s in t.planning.state_objects}
    assigned = [a for a in observed.assignments if a.scope == "module"]
    reliable = observed.analysis_mode == "ast" and not any("ERROR/missing" in d for d in observed.diagnostics)
    if reliable:
        for symbol in bundle.symbols:
            if (symbol.direction == 'internal' and symbol.declaration_owner
                    and (not task_id or symbol.declaration_owner == task_id)
                    and symbol.name not in observed.declarations):
                add('missing_owned_declaration', 'fail', f"Missing declaration owned by {symbol.declaration_owner}: {symbol.name}",
                    expected=f"{symbol.name} width={symbol.width}", actual='not declared')
        fixed_connections = [c for c in bundle.connections if not task_id or c.task_id == task_id]
        if fixed_connections:
            def normalize(text):
                return sized_literal(text) or re.sub(r'\s+', '', text)
            for instance in observed.instances:
                candidates = [c for c in fixed_connections if c.module == instance['module']
                              and (not c.instance or c.instance == instance['name'])]
                for port, signal in instance['ports'].items():
                    expected = [c.signal for c in candidates if c.port == port]
                    if not any(normalize(value) == normalize(signal) for value in expected):
                        add('child_connection', 'fail', f"Child port binding drift: {instance['module']}.{port}",
                            line=instance['line'], expected=str(expected), actual=signal)
            if not task_id:
                for connection in fixed_connections:
                    if not any(i['module'] == connection.module and (not connection.instance or i['name'] == connection.instance)
                               and normalize(i['ports'].get(connection.port, '')) == normalize(connection.signal)
                               for i in observed.instances):
                        add('missing_child_connection', 'fail', f"Expected child connection is missing: {connection.module}.{connection.port}",
                            expected=connection.signal)
        permissions = [p for t in tasks for p in t.may_write]
        complete = all(t.binding_complete for t in tasks)
        for target in observed.potential_writes:
            unauthorized = complete and not any(covers(p, target) for p in permissions)
            add("function_shared_write", "fail" if unauthorized else "unknown",
                f"Helper can write shared signal {target}; call-site elaboration is required", actual=target)
        if task_id:
            allowed_states = {a.state_id for a in tasks[0].planning.state_accesses if a.role in {"read", "compute_next", "commit", "hold"}}
            for signal in observed.reads:
                symbol = bindings.get(signal)
                if symbol is None:
                    continue
                if symbol.state_id and symbol.state_id not in allowed_states:
                    add("state_read_permission", "fail", f"Task reads unauthorized persistent state {symbol.state_id}", actual=signal)
                elif complete and symbol.direction == "internal" and task_id not in {*symbol.consumers, symbol.driver_owner}:
                    add("read_permission", "fail", f"Task is not a consumer of shared value {signal}", actual=signal)
        for a in assigned:
            for target in a.targets:
                symbol = bindings.get(base_signal(target))
                authorized = any(covers(p, target) for p in permissions)
                if symbol and symbol.direction == "input":
                    add("input_drive", "fail", f"Input {target} is assigned", line=a.line)
                elif not authorized and (complete or symbol and symbol.driver_owner):
                    add("write_permission", "fail", f"Unauthorized write to {target}", line=a.line,
                        expected=str(permissions), actual=target)
                if symbol and symbol.state_id in state_objects:
                    clock = state_objects[symbol.state_id].clock_domain
                    if clock in bindings and bindings[clock].direction == "input" and not any(e.endswith(f" {clock}") for e in a.clock_events):
                        add("state_clock", "fail", f"Persistent state {symbol.state_id} is not updated in its planned clock domain",
                            line=a.line, expected=clock, actual=str(a.clock_events))
        for name, sites in observed.declaration_sites.items():
            if len(sites) > 1:
                add("duplicate_declaration", "fail", f"Repeated declaration of {name}", line=sites[-1])
            symbol = bindings.get(name)
            if task_id and symbol and symbol.direction != "internal":
                add("declaration_permission", "fail", f"Port {name} is declared by the module skeleton", line=sites[0])
            elif task_id and complete and not any(base_signal(p) == name for t in tasks for p in t.may_declare):
                add("declaration_permission", "fail", f"Task is not authorized to declare {name}", line=sites[0])
            # Full-module interface declarations are legitimate; fragments must
            # not redeclare a shared symbol owned by another task.
            if task_id and symbol and symbol.declaration_owner and symbol.declaration_owner != task_id:
                add("declaration_permission", "fail", f"{name} declaration belongs to {symbol.declaration_owner}", line=sites[0])
            if symbol:
                a, b = _width(symbol.width), _width(observed.declarations[name])
                if a is not None and b is not None and a != b:
                    add("width", "fail", f"Width mismatch for {name}", line=sites[0],
                        expected=symbol.width, actual=observed.declarations[name])
        for name, sites in observed.functions.items():
            if len(sites) > 1:
                add("duplicate_helper", "fail", f"Duplicate module helper {name}", line=sites[-1])
        if observed.complete:
            for task in tasks:
                for relation in task.relations:
                    if relation.kind != "invariant" and not any(overlaps(relation.target, t) for a in assigned for t in a.targets):
                        add("missing_drive", "fail", f"Required relationship target {relation.target} has no driver", obligation_id=relation.obligation_id)
        drivers = [(target, a) for a in assigned for target in a.targets]
        for i, (target, a) in enumerate(drivers):
            for other, b in drivers[i+1:]:
                if a.process_id != b.process_id and overlaps(target, other):
                    add("multiple_drivers", "fail", f"Overlapping processes drive {target} and {other}", line=b.line)
        if has_combinational_cycle(assigned):
            add("comb_cycle", "fail", "Observed dependency cycle without a register boundary")
        if task_id:
            task = tasks[0]
            for process in observed.processes:
                if task.process_kind in {"combinational", "declarations", "helper"} and process["kind"] in {"sequential", "initial"}:
                    add("unexpected_state", "fail", "Task introduces an unauthorized sequential/initial process", line=process["line"])
        elif tasks and all(t.process_kind in {"combinational", "declarations", "helper", "instance"} for t in tasks):
            for process in observed.processes:
                if process["kind"] in {"sequential", "initial"}:
                    add("unexpected_state", "fail", "Purely combinational module acquired a sequential/initial process", line=process["line"])
        for task in tasks:
            for relation in task.relations:
                writes = [a for a in assigned if any(overlaps(t, relation.target) for t in a.targets)]
                if relation.kind == "combinational" and any(a.clock_events for a in writes):
                    add("extra_latency", "fail", f"Combinational target {relation.target} is clocked", obligation_id=relation.obligation_id)
                if relation.kind == "state_update" and writes:
                    expected_edge = f"{relation.edge} {relation.clock}"
                    if any(expected_edge not in a.clock_events for a in writes):
                        add("clock_edge", "fail", f"Wrong clock edge for {relation.target}", expected=expected_edge,
                            obligation_id=relation.obligation_id)
                    reset_event = f"{'negedge' if relation.reset_active == 0 else 'posedge'} {relation.reset}"
                    allowed_events = {expected_edge}
                    if relation.reset_kind == "asynchronous":
                        allowed_events.add(reset_event)
                    if any(set(a.clock_events) - allowed_events for a in writes):
                        add("clock_reset_events", "fail", f"Unexpected clock/reset events for {relation.target}",
                            expected=str(sorted(allowed_events)), obligation_id=relation.obligation_id)
                    if relation.reset_kind == "asynchronous" and any(reset_event not in a.clock_events for a in writes):
                        add("reset_event", "fail", f"Missing asynchronous reset event for {relation.target}", expected=reset_event)
        for process in observed.processes:
            if process["kind"] != "combinational":
                continue
            assignments = [a for a in assigned if a.process_id == process["id"]]
            sensitivity = process["sensitivity"]
            if sensitivity and "*" not in sensitivity and observed.complete:
                needed = {s for a in assignments for s in [*a.reads, *a.control_reads]}
                missing = needed - set(re.findall(r"[A-Za-z_][\w$]*", sensitivity))
                if missing:
                    add("sensitivity", "fail", f"Sensitivity list omits {sorted(missing)}", line=process["line"])
            for target in {t for a in assignments for t in a.targets}:
                paths = [a.conditions for a in assignments if target in a.targets]
                if paths and all(paths):
                    # Establish coverage only for one simple if/else pair. More
                    # complicated paths remain unknown, never a guessed pass.
                    unconditional = any(len(p) == 1 and [f"!({p[0]})"] in paths for p in paths)
                    add("comb_coverage", "unknown" if not unconditional else "pass",
                        f"Assignment coverage {'requires behavior checking' if not unconditional else 'covers if/else'}: {target}", line=process["line"])
    for task in tasks:
        if not task.binding_complete:
            add("binding_coverage", "unknown", f"Shared bindings/permissions incomplete for {task.task_id}")
        for obligation in task.obligation_ids:
            add(f"obligation:{obligation}", "unknown", "Behavior requires an independently executed relation or system verification",
                obligation_id=obligation)
    return report


def compose(bundle, entries, fragment_text):
    by_task = {e["subtask_id"]: e for e in entries}
    plan = CompositionPlan(module=bundle.module, contract_fingerprint=bundle.contract_fingerprint,
                           fragments_fingerprint=fingerprint(fragment_text))
    drivers, declarations = [], {}
    for task in bundle.tasks:
        entry = by_task.get(task.task_id)
        failed = entry and any(i.get("status") == "fail" for i in entry.get("checks", {}).get("items", []))
        missing = not entry or not entry.get("observed")
        if missing:
            plan.missing_tasks.append(task.task_id)
        plan.actions.append(CompositionAction(task_id=task.task_id,
            action="complete_missing" if missing else "rewrite" if failed else "retain",
            reason="Missing fragment" if missing else "Resolve reported contract deviations" if failed else "Preserve checked local behavior",
            obligation_ids=task.obligation_ids))
        observed = entry.get("observed", {}) if entry else {}
        for name in observed.get("declarations", {}):
            declarations.setdefault(name, []).append(task.task_id)
        for name in observed.get("functions", {}):
            declarations.setdefault(name, []).append(task.task_id)
        for a in observed.get("assignments", []):
            if a["scope"] == "module":
                drivers.extend((t, task.task_id, a) for t in a["targets"])
    for name, owners in declarations.items():
        if len(owners) > 1:
            plan.issues.append(ContractCheckItem(id="declaration_conflict", status="fail", method="composition",
                message=f"{name} declared by {owners}"))
    for i, (target, owner, a) in enumerate(drivers):
        for other, other_owner, b in drivers[i+1:]:
            if owner != other_owner and overlaps(target, other):
                plan.issues.append(ContractCheckItem(id="ownership_conflict", status="fail", method="composition",
                    message=f"{target}/{other} driven by {owner} and {other_owner}; coordinate in one owner", line=b["line"]))
    for symbol in bundle.symbols:
        actual = {owner for t, owner, _ in drivers if base_signal(t) == symbol.name}
        actual_consumers = sorted(task for task, e in by_task.items() if symbol.name in e.get("observed", {}).get("reads", []))
        for consumer in symbol.consumers:
            plan.relations.append({"kind": "data", "symbol": symbol.name,
                "producers": sorted(actual), "consumer": consumer, "width": symbol.width,
                "actual_consumers": actual_consumers, "logical_value": symbol.logical_value})
            if symbol.direction == "internal" and not actual:
                plan.issues.append(ContractCheckItem(id="missing_producer", status="unknown", method="composition",
                    task_id=consumer, message=f"No observed producer for {symbol.name}"))
    states = {s.state_id: s for t in bundle.tasks for s in t.planning.state_objects}
    for state_id, state in states.items():
        bindings = [s.name for s in bundle.symbols if s.state_id == state_id]
        owners = [t.task_id for t in bundle.tasks if any(a.state_id == state_id and a.role == "commit" for a in t.planning.state_accesses)]
        providers = [t.task_id for t in bundle.tasks if any(a.state_id == state_id and a.role == "compute_next" for a in t.planning.state_accesses)]
        local_storage = any(a.state_id == state_id and a.role in {"commit", "reset", "hold"} for t in bundle.tasks for a in t.planning.state_accesses)
        plan.relations.append({"kind": "state" if local_storage else "external_state", "state_id": state_id, "bindings": bindings,
            "commit_owner": owners[0] if len(owners) == 1 else None,
            "next_value_providers": providers, "clock_domain": state.clock_domain,
            "reset_requirement": state.reset_behavior, "coordination": "Keep reset, commit and hold in the unique planned storage owner"})
        if not bindings or local_storage and len(owners) != 1:
            plan.issues.append(ContractCheckItem(id="state_coordination", status="fail" if len(owners) > 1 else "unknown",
                method="composition", message=f"State {state_id}: bindings={bindings}, commit owners={owners}"))
    # Runtime combinational dependencies are distinct from task generation order.
    from ..schemas.generation_contracts import ObservedAssignment
    assignments = []
    for task_id, entry in by_task.items():
        for a in entry.get("observed", {}).get("assignments", []):
            item = ObservedAssignment.model_validate(a)
            item.process_id = f"{task_id}:{item.process_id}"
            assignments.append(item)
    if has_combinational_cycle(assignments):
        plan.issues.append(ContractCheckItem(id="comb_cycle", status="fail", method="composition",
                                            message="Observed dependency cycle without a register boundary"))
    providers = {(t.task_id, r.id): r for t in bundle.tasks for r in t.relations}
    for task in bundle.tasks:
        for assumption in task.assumptions:
            provider = by_task.get(assumption.provider_task_id, {})
            relation = providers.get((assumption.provider_task_id, assumption.provider_relation_id))
            matches = assumption_matches(assumption, relation)
            proven = matches and any(i.get("id") == assumption.provider_relation_id and i.get("status") == "pass"
                         and i.get("method") == "simulation" for i in provider.get("checks", {}).get("items", []))
            plan.issues.append(ContractCheckItem(id=assumption.id, status="pass" if proven else "unknown",
                method="composition", task_id=task.task_id, source_refs=assumption.source_refs,
                message="Provider relationship passed finite checks" if proven else "Assumption remains unfulfilled; requires provider/environment validation"))
    return plan


def assumption_matches(assumption, relation):
    def normalize(text):
        return re.sub(r"\s+", "", text)
    return bool(not assumption.external and assumption.expression and relation and relation.kind == "invariant"
        and normalize(relation.expression) == normalize(assumption.expression)
        and normalize(relation.guard) in {"1", "1'b1"}
        and normalize(relation.applies_when) in {"1", "1'b1"})


def plan_composition(client, root, bundle, entries, fragments):
    plan = compose(bundle, entries, fragments)
    if bundle.refinement_status == "complete" or any(t.process_kind != "unknown" for t in bundle.tasks):
        from ..schemas.generation_contracts import CompositionDecisionPatch
        def validate(payload):
            patch = CompositionDecisionPatch.model_validate(payload)
            result = plan.model_copy(deep=True)
            by_id = {a.task_id: a for a in result.actions}
            seen = set()
            for action in patch.actions:
                if action.task_id not in by_id or action.task_id in seen:
                    raise ValueError("Composition patch contains unknown or duplicate task ID")
                seen.add(action.task_id)
                before = by_id[action.task_id]
                before.action, before.reason = action.action, action.reason
            result.renames = patch.renames
            private_names = {name for entry in entries for field in ("declarations", "functions", "local_symbols")
                             for name in entry.get("observed", {}).get(field, {})}
            validate_shared_renames(bundle, result.renames, extra_names=private_names)
            result.agent_planned = True
            return result
        try:
            plan = ContractHarness(client, root, module=bundle.module, stage="stage6_contract_plan").run(
                instructions="Return a CompositionDecisionPatch JSON with only changed actions (task_id, action, reason) and the complete proposed renames map. Omitted actions retain their program defaults. Do not copy fingerprints, issues, relations, obligation ownership or missing_tasks; the program preserves them. Resolve integration issues and coordinate state owners without weakening requirements. Renames must be bijective, capture-free, internal only, and applied to all uses. Schema: " + json.dumps(CompositionDecisionPatch.model_json_schema()),
                context={"program_plan": plan.model_dump(), "expected": bundle.model_dump(), "fragments": fragments}, validate=validate)
        except Exception as exc:
            plan.diagnostics.append(f"Agent planning unavailable; deterministic plan retained: {exc}")
    atomic_write_json(ArtifactLayout(root).composition_plan(bundle.module), plan.model_dump())
    return plan


def check_module(root, module, code, *, phase, support_files=(), simulate=True, config=None):
    config = config or GenerationContractConfig()
    layout = ArtifactLayout(root)
    bundle = load_bundle(layout.generation_contract_bundle(module))
    bundle, renames = binding_view(layout, bundle)
    observed = analyze_rtl(code, full_module=True, child_interfaces=support_interfaces(support_files))
    report = check_observed(bundle, observed, phase=phase)
    tool = shutil.which("verilator")
    tool_stat = Path(tool).stat() if tool else None
    report.check_input_fingerprint = fingerprint({"code": code, "expected": bundle.contract_fingerprint,
        "checker": CHECKER_VERSION, "config": config.model_dump(),
        "physical_renames": renames,
        "support": _dependency_hashes(support_files),
        "tool": [tool, tool_stat.st_size, tool_stat.st_mtime_ns] if tool_stat else None})
    # Changed RTL invalidates witnesses, not already consumed repair turns for
    # this frozen contract. In particular post-syntax checks retain that cost.
    try:
        previous = ContractCheckReport.model_validate(read_artifact(layout.contract_checks(module)))
        if previous.contract_fingerprint == report.contract_fingerprint:
            report.repair_attempts = previous.repair_attempts
    except (OSError, ValueError):
        pass
    original_ports = {(s.name, s.direction, _width(s.width)) for s in bundle.symbols if s.direction != "internal"}
    actual_ports = {(p["name"], p["direction"], _width(p["width"])) for p in observed.ports}
    if original_ports and observed.complete and original_ports != actual_ports:
        report.items.append(ContractCheckItem(id="interface", status="fail", method="static", message="Merged module interface differs from expected contract"))
    # No stale simulation result survives a source or expected-contract change.
    cached_simulation = False
    if simulate:
        path = layout.contract_checks(module)
        try:
            old = ContractCheckReport.model_validate(read_artifact(path))
            terminal = all(i.status in {"pass", "fail"} for i in old.items if i.method == "simulation")
            complete = {i.id for i in old.items if i.method == "simulation"} == {r.id for t in bundle.tasks for r in t.relations}
            if complete and old.check_input_fingerprint == report.check_input_fingerprint and (terminal or phase == "final"):
                report.items.extend(i for i in old.items if i.method == "simulation")
                report.tool_errors.extend(old.tool_errors)
                report.artifacts.extend(old.artifacts)
                report.repair_attempts = old.repair_attempts
                cached_simulation = True
            else:
                raise ValueError("Check inputs changed")
        except (OSError, ValueError):
            trace = layout.contract_traces(module) / report.check_input_fingerprint / "base"
            items, errors = run_behavior_checks(bundle, code,
                trace,
                phase=phase, support_files=support_files, **config.behavior_options())
            report.items.extend(items)
            report.tool_errors.extend(errors)
            if trace.is_dir():
                report.artifacts.append(str(trace.relative_to(layout.case_root)))
    providers = {(t.task_id, r.id): r for t in bundle.tasks for r in t.relations}
    # Discharge assumptions only from independently executed provider relations.
    # A cycle of mutually assumed relationships cannot bootstrap itself.
    satisfied = set()
    for _ in range(len(bundle.tasks)):
        passed = {i.id for i in report.items if i.method == "simulation" and i.status == "pass"}
        newly = {a.id for t in bundle.tasks for a in t.assumptions
                 if assumption_matches(a, providers.get((a.provider_task_id, a.provider_relation_id))) and a.provider_relation_id in passed}
        if newly <= satisfied:
            break
        satisfied |= newly
        if simulate and not cached_simulation:
            trace = layout.contract_traces(module) / report.check_input_fingerprint / f"assumptions_{len(satisfied)}"
            items, errors = run_behavior_checks(bundle, code,
                trace,
                phase=phase, support_files=support_files, satisfied_assumptions=satisfied, **config.behavior_options())
            report.items = [i for i in report.items if i.method != "simulation"] + items
            report.tool_errors.extend(errors)
            if trace.is_dir():
                report.artifacts.append(str(trace.relative_to(layout.case_root)))
    for task in bundle.tasks:
        for assumption in task.assumptions:
            report.items.append(ContractCheckItem(id=f"assumption:{assumption.id}", status="pass" if assumption.id in satisfied else "unknown",
                method="composition", task_id=task.task_id, source_refs=assumption.source_refs,
                message="Provider passed finite behavior checks" if assumption.id in satisfied else "Unfulfilled assumption; environment/provider evidence required"))
        for item in report.items:
            if item.id.startswith("obligation:") and item.obligation_id in task.obligation_ids:
                checked = [i for i in report.items if i.method == "simulation" and i.obligation_id == item.obligation_id]
                if checked and all(i.status == "pass" for i in checked):
                    item.status, item.method = "pass", "coverage"
                    item.message = "Associated expected relations passed finite checks; natural-language completeness is not proven"
    atomic_write_json(layout.contract_checks(module), report.model_dump())
    return report


def write_summary(root, modules, *, generation_records=(), fragment_records=()):
    layout = ArtifactLayout(root)
    results = []
    generation = {r.module: r for r in generation_records}
    fragments = {r.module: r for r in fragment_records}
    for module in modules:
        try:
            record = generation.get(module)
            if record is not None and (record.status != "completed" or not record.merged_file):
                raise ValueError("No completed module deliverable in this execution")
            report = ContractCheckReport.model_validate(read_artifact(layout.contract_checks(module)))
            live = layout.rtl / f"{module}.v"
            if not live.is_file() or report.code_fingerprint != fingerprint(live.read_text()):
                raise ValueError("Final RTL missing or evidence is stale")
            if report.contract_fingerprint != load_bundle(layout.generation_contract_bundle(module)).contract_fingerprint:
                raise ValueError("Final expected contract changed")
            counts = {s: sum(i.status == s for i in report.items) for s in ("pass", "fail", "unknown", "skipped")}
            results.append({"module": module, "phase": report.phase, "code_fingerprint": report.code_fingerprint,
                "checks": counts, "tool_errors": report.tool_errors, "repair_attempts": report.repair_attempts,
                "verification": "failed" if counts["fail"] else "incomplete" if counts["unknown"] or counts["skipped"] or report.tool_errors else "checked"})
        except (OSError, ValueError) as exc:
            results.append({"module": module, "verification": "unavailable", "reason": str(exc)})
        result = results[-1]
        record = generation.get(module)
        result["generation_status"] = record.status if record else "unreported"
        result["generation_error"] = record.error if record else ""
        fragment = fragments.get(module)
        result["failed_subtasks"] = fragment.failed_subtasks if fragment else {}
        try:
            bundle = load_bundle(layout.generation_contract_bundle(module))
            relations = [r for t in bundle.tasks for r in t.relations]
            result["refinement"] = {
                "status": bundle.refinement_status,
                "tasks": len(bundle.tasks),
                "bound_tasks": sum(t.binding_complete for t in bundle.tasks),
                "symbols": len(bundle.symbols),
                "primary_obligations": sum(len(t.obligation_ids) for t in bundle.tasks),
                "obligations_with_relations": len({r.obligation_id for r in relations}),
                "relations": len(relations),
                "layout_bound_symbols": sum(s.layout is not None for s in bundle.symbols),
                "child_port_connections": len(bundle.connections),
                "binding_revision": bundle.binding_revision,
                "expected_read_bindings": len(bundle.expected_read_bindings),
                "unresolved": bundle.diagnostics,
            }
            work_states = []
            for work_path in layout.contract_refinement(module).glob("*/*.json"):
                work = read_artifact(work_path)
                if (work.get("schema_version") == "contract_refinement_work_v1"
                        and work.get("source_fingerprint") == bundle.source_fingerprint):
                    work_states.append(work)
            result["refinement"]["allocated_turns"] = sum(w["total_attempts"] for w in work_states) if work_states else None
            result["refinement"]["pending_items"] = sum(len(w.get("issues", [])) for w in work_states) if work_states else None
            live_report = ContractCheckReport.model_validate(read_artifact(layout.contract_checks(module)))
            if (live_report.code_fingerprint == fingerprint((layout.rtl / f"{module}.v").read_text())
                    and live_report.contract_fingerprint == bundle.contract_fingerprint):
                result["refinement"]["relation_results"] = {status: sum(
                    i.method == "simulation" and i.status == status for i in live_report.items)
                    for status in ("pass", "fail", "unknown", "skipped")}
        except (OSError, ValueError):
            pass
        try:
            sidecar = read_artifact(layout.stage5_contracts(module))
            result["fragment_repair_attempts"] = sum(e.get("checks", {}).get("repair_attempts", 0) for e in sidecar.get("contracts", []))
            composition = read_artifact(layout.composition_plan(module))
            result["composition_issues"] = [i for i in composition.get("issues", []) if i["status"] != "pass"]
        except (OSError, ValueError):
            pass
    payload = {"schema_version": "contract_summary_v1", "checker_version": CHECKER_VERSION,
               "execution_complete": len(results) == len(modules),
               "generation_complete": bool(generation) and all(r.status == "completed" for r in generation.values()),
               "verification_status": "failed" if any(r["verification"] == "failed" for r in results)
                   else "checked" if results and all(r["verification"] == "checked" for r in results) else "incomplete",
               "modules": results, "claim": "Finite checks and coverage only; not a proof of functional correctness"}
    atomic_write_json(layout.contract_summary(), payload)
    return payload
