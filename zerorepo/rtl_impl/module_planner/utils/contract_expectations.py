"""Finite consistency checks between Expected rules, before seeing candidate RTL.

A counterexample rejects conflicting proposals together. No counterexample is
only bounded evidence, never a proof that the natural-language model is correct.
"""
from __future__ import annotations

from itertools import combinations

from ..schemas.generation_contracts import BehaviorRelation, ExpectedFragmentContract
from .contract_analysis import base_signal, bit_interval, overlaps
from .contract_behavior import _width, run_behavior_checks


def next_expression(relation):
    expression = f"({relation.guard}) ? ({relation.expression}) : ({relation.target})"
    if relation.reset_kind != "none":
        expression = (f"({relation.reset} == 1'b{relation.reset_active}) ? "
                      f"({relation.reset_value}) : ({expression})")
    return expression


def check_expected_consistency(bundle, relations, root, **options):
    symbols = {s.name: s for s in bundle.symbols}
    pairs, checks = {}, []
    unknown = []
    for a, b in combinations(relations, 2):
        if a.kind != "state_update" or b.kind != "state_update" or not overlaps(a.target, b.target):
            continue
        if (a.clock, a.edge) != (b.clock, b.edge) or a.assumptions or b.assumptions:
            unknown.append({"relations": [a.id, b.id], "reason": "Different sampling domains or undischarged assumptions"})
            continue
        width = _width(symbols[base_signal(a.target)].width)
        if not width:
            unknown.append({"relations": [a.id, b.id], "reason": "Unresolved width"})
            continue
        ai, bi = bit_interval(a.target) or (0, width - 1), bit_interval(b.target) or (0, width - 1)
        low, high = max(ai[0], bi[0]), min(ai[1], bi[1])
        mask = (1 << (high-low+1))-1
        ea = f"(({next_expression(a)}) >> {low-ai[0]}) & {width}'h{mask:x}"
        eb = f"(({next_expression(b)}) >> {low-bi[0]}) & {width}'h{mask:x}"
        key = f"expected_pair_{len(checks)}"
        pairs[key] = [a.id, b.id]
        checks.append(BehaviorRelation(id=key, obligation_id=a.obligation_id, kind="invariant",
            expression=f"!(({a.applies_when}) && ({b.applies_when})) || (({ea}) == ({eb}))"))
    if not checks:
        return [], {"pairs": [], "unverified": unknown, "tool_errors": []}
    probe = bundle.model_copy(deep=True)
    probe.module = "expected_inputs"
    probe.tasks = [ExpectedFragmentContract(task_id="expected_consistency", relations=checks)]
    for symbol in probe.symbols:
        symbol.direction = "input"
    ports = []
    for symbol in probe.symbols:
        width = _width(symbol.width)
        if not width:
            return [], {"pairs": [], "unverified": [*unknown, {"reason": "Unresolved symbol width"}], "tool_errors": []}
        ports.append(f"input [{width-1}:0] {symbol.name}")
    code = "module expected_inputs(" + ", ".join(ports) + "); endmodule"
    items, errors = run_behavior_checks(probe, code, root, phase="expected_consistency", **options)
    conflicts = [pairs[item.id] for item in items if item.status == "fail"]
    return conflicts, {"pairs": [{"relations": pairs[i.id], "result": i.model_dump()} for i in items],
                       "unverified": unknown, "tool_errors": errors}
