"""Strict AST evidence for generation contracts; no heuristic success fallback."""
from __future__ import annotations

import re
from pathlib import Path

from ..schemas.observed import ObservedAssignment, ObservedFragmentContract
from .local_repair import fingerprint


def support_interfaces(paths):
    from zerorepo.rtl_impl.port_contracts import ansi_module_ports
    interfaces = {}
    for path in paths:
        if Path(path).is_file():
            code = Path(path).read_text()
            name = re.search(r"\bmodule\s+([A-Za-z_][\w$]*)", code)
            if name:
                interfaces[name[1]] = [{"name": p.name, "direction": p.direction, "width": p.width} for p in ansi_module_ports(code)]
    import os
    descriptor = os.environ.get("ZEROREPO_RTL_MODULE_DESCRIPTOR")
    if descriptor:
        import json
        from zerorepo.experiments.module_context import external_interfaces
        desc = json.loads(Path(descriptor).read_text())
        context = json.loads((Path(desc["snapshot"]) / "task_context.json").read_text())
        interfaces.update({item["module"]: item["ports"] for item in external_interfaces(context)})
    return interfaces


def descendants(node):
    yield node
    for child in node.named_children:
        yield from descendants(child)


def ancestor(node, types):
    current = node.parent
    while current is not None:
        if current.type in types:
            return current
        current = current.parent
    return None


def parse_contract_ast(parser, source, net_select_groups=()):
    """Resolve known grammar ambiguities without editing candidate RTL.

    Parenthesize one element of an expression concatenation, so it cannot be
    parsed as an increment lvalue. An offset map keeps every extracted span in
    the ORIGINAL bytes. Compiler-proven adjacent net indices use the same
    mapping. Unresolved parse errors remain explicit extraction failures.
    """
    original_offsets = None
    if net_select_groups:
        # Compiler-proven net array selections trigger a grammar bug in
        # constant_select1. In the AST view only, q[i][j] becomes q[{i,j}].
        # Every identifier/index remains visible and spans resolve to q[i][j].
        # The real source is independently compiled without this transform.
        masked = re.sub(rb'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"',
                        lambda m: b' ' * len(m[0]), source, flags=re.S)
        replace, insert = {}, {}
        for group in net_select_groups:
            ends = []
            for start in group:
                depth = 0
                for pos in range(start, len(masked)):
                    if masked[pos] == ord('['):depth += 1
                    elif masked[pos] == ord(']'):
                        depth -= 1
                        if depth == 0:ends.append(pos);break
                else:raise ValueError('Compiler index location could not be resolved')
            if any(masked[a+1:b].strip() for a,b in zip(ends,group[1:])):
                raise ValueError('Compiler net indices are not adjacent')
            insert[group[0]+1] = b'{'
            insert[ends[-1]] = b'}'
            for end,start in zip(ends,group[1:]):
                replace[end],replace[start] = b',',b''
        normalized, original_offsets = bytearray(), []
        for pos in range(len(source)+1):
            extra = insert.get(pos,b'')
            normalized.extend(extra);original_offsets.extend([pos]*len(extra))
            if pos < len(source):
                value = replace.get(pos,source[pos:pos+1])
                normalized.extend(value);original_offsets.extend([pos]*len(value))
        original_offsets.append(len(source))
        source = bytes(normalized)
    tree = parser.parse(source)
    spans = set()
    pending = [tree.root_node]
    while pending:
        node = pending.pop()
        pending.extend(node.children)  # Missing operators are anonymous nodes.
        # Under unary/binary operators the same concatenation ambiguity can
        # become an erroneous casting_type rather than a missing increment.
        # Parentheses around one element preserve the original expression;
        # unrelated ERROR nodes must still survive the second parse.
        if (node.type == 'constant_concatenation'
                and ancestor(node, {'casting_type'}) is not None
                and ancestor(node, {'ERROR'}) is not None):
            element = next((n for n in node.named_children if n.type == 'constant_expression'), None)
            if element is not None:
                spans.add((element.start_byte, element.end_byte))
        if not node.is_missing or node.type != '++':
            continue
        expression = ancestor(node, {'inc_or_dec_expression'})
        if expression is None:
            continue
        lvalue = next((n for n in expression.named_children if n.type == 'variable_lvalue'), None)
        if lvalue is None or not source[lvalue.start_byte:lvalue.end_byte].strip().startswith(b'{'):
            continue
        element = next((n for n in lvalue.named_children if n.type == 'variable_lvalue'), None)
        if element is not None:
            spans.add((element.start_byte, element.end_byte))
    if not spans:
        return tree, original_offsets, len(net_select_groups)
    opens, closes = {}, {}
    for start, end in spans:
        opens[start] = opens.get(start, 0) + 1
        closes[end] = closes.get(end, 0) + 1
    normalized, offsets = bytearray(), []
    for position in range(len(source)+1):
        for char, count in ((ord(')'), closes.get(position, 0)), (ord('('), opens.get(position, 0))):
            normalized.extend([char]*count)
            offsets.extend([position]*count)
        if position < len(source):
            normalized.append(source[position])
            offsets.append(position)
    offsets.append(len(source))
    if original_offsets is not None:offsets = [original_offsets[p] for p in offsets]
    return parser.parse(bytes(normalized)), offsets, len(spans) + len(net_select_groups)


def base_signal(target):
    return target.split("[", 1)[0].strip()


def sized_literal(expression):
    match = re.fullmatch(r"\s*(\d+)'([bBoOdDhH])([0-9a-fA-F_]+)\s*", expression)
    if match is None:
        return None
    width = int(match[1])
    if width < 1 or width > 65536:
        return None
    try:
        value = int(match[3].replace('_', ''), {'b':2,'o':8,'d':10,'h':16}[match[2].lower()])
    except ValueError:
        return None
    return (width, value) if value < (1 << width) else None


def bit_interval(target):
    """None means whole signal or an unresolved select, conservatively overlapping."""
    match = re.fullmatch(r"[\w$]+\[(\d+)(?::(\d+))?\]", target.replace(" ", ""))
    if not match:
        return None
    a, b = int(match[1]), int(match[2] or match[1])
    return min(a, b), max(a, b)


def overlaps(left, right):
    if base_signal(left) != base_signal(right):
        return False
    def dimensions(target):
        return [bit_interval('x[' + d + ']') for d in re.findall(r'\[([^\]]+)\]', target)]
    # Array elements at different constant indices are distinct drivers. An
    # unresolved index/whole array remains conservatively overlapping.
    return all(a is None or b is None or max(a[0], b[0]) <= min(a[1], b[1])
               for a,b in zip(dimensions(left), dimensions(right)))


def covers(permission, target):
    if base_signal(permission) != base_signal(target):
        return False
    a, b = bit_interval(permission), bit_interval(target)
    if "[" not in permission:
        return True
    return permission.replace(" ", "") == target.replace(" ", "") or (
        a is not None and b is not None and a[0] <= b[0] <= b[1] <= a[1])


def has_combinational_cycle(assignments):
    """Respect blocking statement order; cut every clocked assignment boundary."""
    graph, local_values = {}, {}
    for a in assignments:
        if a.scope != "module" or a.clock_events:
            continue
        local = local_values.setdefault(a.process_id, {})
        dependencies = set()
        for signal in [*a.reads, *a.control_reads]:
            dependencies.update(local.get(signal, {signal}) if a.operator == "=" else {signal})
        for target in a.targets:
            name = base_signal(target)
            if a.operator == "=":
                # Partial/conditional writes retain other possible predecessors.
                previous = local.get(name, set()) if a.conditions or "[" in target else set()
                local[name] = previous | dependencies
                graph[name] = set(local[name])
            else:
                graph.setdefault(name, set()).update(dependencies)
    visited, active = set(), set()
    def visit(node):
        if node in active:
            return True
        if node in visited:
            return False
        active.add(node)
        found = any(visit(child) for child in graph.get(node, []))
        active.remove(node)
        visited.add(node)
        return found
    return any(visit(node) for node in graph)


def analyze_rtl(code, *, module_frame="", full_module=False, child_interfaces=None, net_select_groups=()):
    report = ObservedFragmentContract(code_fingerprint=fingerprint(code))
    prefix = ""
    if not full_module:
        # Interface declarations are evidence for resolving child connections, not
        # declarations contributed by the fragment. Keep a precise line offset.
        frame = module_frame.strip()
        # Skeleton block markers are planning metadata, not candidate RTL.
        # Replace them with empty lines to keep the original source offsets.
        frame = re.sub(r"(?m)^.*<block:[^\n>]+>.*$", "", frame)
        frame = re.sub(r"(?m)^[ \t]*//[ \t]*STAGE5_SUBTASK_(?:BEGIN|END)[^\n]*$", "", frame)
        prefix = frame.rsplit("endmodule", 1)[0] if frame.startswith("module ") else "module __contract_fragment;"
        prefix = prefix.rstrip() + "\n"
    source = (code if full_module else prefix + code + "\nendmodule\n").encode()
    offset = prefix.count("\n")
    try:
        from zerorepo.rtl_impl.debug_agent.trace_slicer import _get_ts_parser
        # Compiler locations are relative to the full submitted module.
        tree, original_offsets, normalized_count = parse_contract_ast(_get_ts_parser(), source, net_select_groups)
    except Exception as exc:
        report.diagnostics.append(f"AST unavailable: {type(exc).__name__}: {exc}")
        return report
    report.analysis_mode = "ast"
    if normalized_count:
        report.diagnostics.append(f"AST disambiguated {normalized_count} constructs; original source spans retained")
    report.complete = not tree.root_node.has_error
    if not report.complete:
        report.diagnostics.append("AST contains ERROR/missing nodes; coverage is incomplete")
    nodes = list(descendants(tree.root_node))

    def text(node):
        start, end = node.start_byte, node.end_byte
        if original_offsets is not None:
            start, end = original_offsets[start], original_offsets[end]
        return source[start:end].decode()

    def line(node):
        return node.start_point.row + 1 - offset

    def identifiers(node):
        return {text(n) for n in descendants(node) if n.type in {"simple_identifier", "escaped_identifier"}}

    def scope(node):
        function = ancestor(node, {"function_declaration", "task_declaration"})
        if function is not None:
            name = next((text(n) for n in descendants(function) if n.type in {"function_identifier", "task_identifier"}), "anonymous")
            return f"function:{name}"
        return "module"

    def declared_names(declaration):
        if declaration.type == 'for_variable_declaration':
            return {text(n) for n in declaration.named_children if n.type in {'simple_identifier','escaped_identifier'}}
        return {text(n.named_children[0]) for n in descendants(declaration)
                if n.type == 'variable_decl_assignment' and n.named_children}

    def lexical_locals(node):
        """Only declarations in this scope and its enclosing scopes are visible."""
        names = set()
        current = node.parent
        while current is not None:
            if current.type in {'seq_block', 'par_block'}:
                for item in current.named_children:
                    if item.type == 'block_item_declaration':names |= declared_names(item)
            elif current.type == 'loop_statement':
                init = next((c for c in current.named_children if c.type == 'for_initialization'), None)
                if init is not None:
                    for decl in descendants(init):
                        if decl.type == 'for_variable_declaration':names |= declared_names(decl)
            current = current.parent
        return names

    functions = {text(n) for n in nodes if n.type in {"function_identifier", "task_identifier"}}
    function_locals = {}
    for node in nodes:
        if node.type in {"function_declaration", "task_declaration"} and line(node) > 0:
            name = next((text(n) for n in descendants(node) if n.type in {"function_identifier", "task_identifier"}), "anonymous")
            report.functions.setdefault(name, []).append(line(node))
            local = {name}
            for declaration in descendants(node):
                if declaration.type in {"tf_port_declaration", "tf_port_item", "variable_decl_assignment"}:
                    local |= identifiers(declaration)
            function_locals[name] = local
            report.local_symbols.extend(local)
    process_nodes = [n for n in nodes if n.type in {"always_construct", "continuous_assign", "initial_construct"} and scope(n) == "module"]
    process_ids = {(n.start_byte, n.end_byte): f"P{i}" for i, n in enumerate(process_nodes)}
    for proc in process_nodes:
        events = [text(n).strip() for n in descendants(proc) if n.type == "event_control"]
        header = events[0] if events else ""
        clocks = re.findall(r"\b(posedge|negedge)\s+([\w$]+)", header)
        kind = "sequential" if clocks else "combinational"
        if proc.type == "initial_construct":
            kind = "initial"
            report.complete = False
            report.diagnostics.append("Initial constructs are not interpreted as hardware guarantees")
        report.processes.append({"id": process_ids[(proc.start_byte, proc.end_byte)], "kind": kind,
            "line": line(proc), "events": [f"{e} {s}" for e, s in clocks],
            "sensitivity": header, "text": text(proc)})

    declaration_types = {"net_declaration", "data_declaration", "ansi_port_declaration", "input_declaration", "output_declaration", "inout_declaration"}
    for decl in nodes:
        if decl.type not in declaration_types or scope(decl) != "module":
            continue
        if ancestor(decl, {"seq_block", "par_block"}) is not None:
            report.local_symbols.extend(declared_names(decl))
            continue
        raw = text(decl)
        width = next((text(n).strip("[] ") for n in descendants(decl) if n.type == "packed_dimension"), "1")
        names = []
        for n in descendants(decl):
            if n.type in {"net_decl_assignment", "variable_decl_assignment", "port_identifier"}:
                ident = next((x for x in descendants(n) if x.type in {"simple_identifier", "escaped_identifier"}), None)
                if ident is not None:
                    names.append(text(ident))
        if decl.type == "ansi_port_declaration":
            direction = re.search(r"\b(input|output|inout)\b", raw)
            for name in dict.fromkeys(names):
                report.ports.append({"name": name, "direction": direction[1] if direction else "unknown", "width": width})
        if line(decl) > 0:
            for name in dict.fromkeys(names):
                report.declarations[name] = width
                report.declaration_sites.setdefault(name, []).append(line(decl))

    # This grammar also parses ordinary array NBA writes as clocking_drive.
    # Resolve that alternative using declarations; a real cb.signal drive must
    # still require clocking-block elaboration, rather than become a DUT driver.
    clocking_names = {text(c) for n in nodes if n.type == 'clocking_declaration'
                      for c in n.named_children if c.type == 'clocking_identifier'}
    assignment_types = {"nonblocking_assignment": "<=", "blocking_assignment": "=", "net_assignment": "assign",
                        "operator_assignment": "=", "clocking_drive": "<="}
    for node in nodes:
        if node.type not in {"net_decl_assignment", "variable_decl_assignment"} or line(node) <= 0 or scope(node) != "module":
            continue
        parts = list(node.named_children)
        if len(parts) < 2 or parts[-1].type not in {"expression", "constant_expression"}:
            continue
        name = text(parts[0])
        local_names = lexical_locals(node)
        if node.type == "variable_decl_assignment":
            report.complete = False
            report.diagnostics.append(f"Variable initialization is not a reset guarantee: {name}")
        report.assignments.append(ObservedAssignment(targets=[name], reads=sorted(identifiers(parts[-1]) - local_names),
            expression=text(parts[-1]), operator="assign" if node.type == "net_decl_assignment" else "initial",
            process_id=f"D{node.start_byte}", scope=f'block:{line(node)}' if name in local_names else 'module', line=line(node)))
    for node in nodes:
        if node.type not in assignment_types or line(node) <= 0:
            continue
        if node.type == "operator_assignment" and ancestor(node, {"blocking_assignment"}) is not None:
            continue
        operands = node
        if node.type == "blocking_assignment":
            operands = next((n for n in node.named_children if n.type == "operator_assignment"), node)
        children = list(operands.named_children)
        if len(children) < 2:
            report.complete = False
            continue
        lhs = next((n for n in children if n.type in {"variable_lvalue", "net_lvalue", "clockvar_expression"}), None)
        if lhs is None:
            report.complete = False
            continue
        if lhs.type == 'clockvar_expression':
            clockvar = next((n for n in lhs.named_children if n.type == 'clockvar'), None)
            if clockvar is None or text(clockvar) in clocking_names:
                report.complete = False
                report.diagnostics.append('Clocking-block drive requires elaboration')
                continue
            leaves = [lhs]
        else:
            leaves = [n for n in descendants(lhs) if n.type in {"variable_lvalue", "net_lvalue"}
                      and not any(c.type in {"variable_lvalue", "net_lvalue"} for c in n.named_children)]
        targets = [re.sub(r"\s+", "", text(n)) for n in leaves]
        rhs = children[-1]
        conditions, controls = [], set()
        current = node.parent
        while current is not None:
            if current.type == "conditional_statement":
                parts = list(current.named_children)
                if len(parts) >= 2:
                    predicate = text(parts[0])
                    then = parts[1]
                    is_then = then.start_byte <= node.start_byte < then.end_byte
                    conditions.append(predicate if is_then else f"!({predicate})")
                    controls |= identifiers(parts[0])
            elif current.type in {"case_statement", "loop_statement"}:
                if current.type == 'case_statement':
                    selector = next((n for n in current.named_children if n.type == 'case_expression'), None)
                    if selector is not None:controls |= identifiers(selector)
                else:
                    # Bounds, initialization and step expressions may read
                    # shared inputs. The loop body is analyzed separately.
                    for part in current.named_children:
                        if part.type in {'for_initialization','expression','for_step'}:
                            controls |= identifiers(part)
                report.complete = False
                report.diagnostics.append(f"{current.type} requires behavioral validation at line {line(current)}")
            current = current.parent
        process = ancestor(node, {"always_construct", "continuous_assign", "initial_construct"})
        process_id = process_ids.get((process.start_byte, process.end_byte), "local") if process else "local"
        if node.type == "net_assignment":
            process_id += f":assign:{node.start_byte}"
        clocks = next((p["events"] for p in report.processes if p["id"] == process_id), [])
        reads = identifiers(rhs) - functions
        # Index expressions on the LHS are reads, never additional write targets.
        reads |= identifiers(lhs) - {base_signal(t) for t in targets}
        operator = assignment_types[node.type]
        op_node = next((n for n in children if n.type == "assignment_operator"), None)
        if op_node is not None:
            operator = text(op_node)
            if operator != "=":
                reads |= {base_signal(t) for t in targets}
        assignment_scope = scope(node)
        if assignment_scope.startswith("function:"):
            name = assignment_scope.split(":", 1)[1]
            global_targets = [t for t in targets if base_signal(t) not in function_locals.get(name, set())]
            if global_targets:
                report.potential_writes.extend(global_targets)
                report.complete = False
                report.diagnostics.append(f"Function {name} writes shared storage; call-site elaboration required")
                if len(global_targets) == len(targets):
                    assignment_scope = f"function_global:{name}"
        local_names = lexical_locals(node)
        if local_names and assignment_scope == "module":
            if targets and all(base_signal(t) in local_names for t in targets):
                assignment_scope = f"block:{line(node)}"
            elif local_names:
                targets = [t for t in targets if base_signal(t) not in local_names]
            report.local_symbols.extend(local_names)
            reads -= local_names
            controls -= local_names
        report.assignments.append(ObservedAssignment(targets=targets, reads=sorted(reads),
            control_reads=sorted(controls), conditions=list(reversed(conditions)), expression=text(rhs),
            operator=operator, process_id=process_id, scope=assignment_scope, clock_events=clocks, line=line(node)))

    for node in nodes:
        if node.type == "checker_instantiation" and line(node) > 0:
            # The grammar parses a single named module port as a checker.
            # An independently supplied module interface resolves this AST
            # ambiguity. Empty parameter syntax preserves module semantics and
            # forces the grammar's module-instantiation branch.
            raw = text(node)
            child_node = next((n for n in node.named_children if n.type == "checker_identifier"), None)
            child = text(child_node) if child_node is not None else ""
            if child not in (child_interfaces or {}):
                report.complete = False
                report.diagnostics.append(f"Checker/module ambiguity requires child interface: {child}")
                continue
            canonical = raw[:len(child)] + " #()" + raw[len(child):]
            nested = analyze_rtl(canonical, child_interfaces=child_interfaces)
            if not nested.instances:
                report.complete = False
                report.diagnostics.append(f"Unresolved single-port instance: {child}")
                continue
            for instance in nested.instances:
                instance["line"] += line(node)-1
                report.instances.append(instance)
            for assignment in nested.assignments:
                assignment.line += line(node)-1
                assignment.process_id = f"single_port:{node.start_byte}:{assignment.process_id}"
                report.assignments.append(assignment)
            report.complete = report.complete and nested.complete
            report.diagnostics.extend(nested.diagnostics)
        if node.type == "hierarchical_instance" and line(node) > 0:
            container = ancestor(node, {"module_instantiation"})
            if container is None:
                report.complete = False
                report.diagnostics.append(f"Unresolved instance at line {line(node)}")
                continue
            child_node = next((n for n in container.named_children if n.type in {"simple_identifier", "module_identifier"}), None)
            child = text(child_node) if child_node is not None else ""
            name_node = next((n for n in node.named_children if n.type == "name_of_instance"), None)
            ports = {}
            for conn in descendants(node):
                if conn.type == "named_port_connection":
                    parts = list(conn.named_children)
                    if parts:
                        ports[text(parts[0])] = text(parts[-1]) if len(parts) > 1 else ""
                elif conn.type == "ordered_port_connection":
                    report.complete = False
                    report.diagnostics.append("Positional child connections need elaboration")
            report.instances.append({"module": child, "name": text(name_node) if name_node else "",
                                     "ports": ports, "line": line(node)})
            interface = (child_interfaces or {}).get(child)
            if interface is None:
                report.complete = False
                report.diagnostics.append(f"Child interface unavailable: {child}")
            else:
                port_by_name = {p["name"]: p for p in interface}
                for port_name, connection in ports.items():
                    port = port_by_name.get(port_name)
                    if port is None:
                        report.diagnostics.append(f"Unknown child port {child}.{port_name}")
                        report.complete = False
                        continue
                    refs = re.findall(r"\b[A-Za-z_][\w$]*\b(?:\[\d+(?::\d+)?\])?", connection)
                    if port["direction"] == "output":
                        report.assignments.append(ObservedAssignment(targets=refs, expression=connection,
                            operator="instance_output", process_id=f"instance:{text(name_node) if name_node else node.start_byte}:{port_name}", line=line(node)))
                    elif port["direction"] == "input":
                        # Literal digits/base markers are not signal reads.
                        input_reads = [] if sized_literal(connection) is not None else [base_signal(r) for r in refs]
                        report.assignments.append(ObservedAssignment(targets=[], reads=input_reads,
                            expression=connection, operator="instance_input", process_id=f"instance:{node.start_byte}", line=line(node)))
                    else:
                        report.complete = False
                        report.diagnostics.append(f"Inout child port requires elaboration: {child}.{port_name}")
    if any(n.type in {"generate_region", "loop_generate_construct", "conditional_generate_construct"} for n in nodes):
        report.complete = False
        report.diagnostics.append("Generate constructs require elaboration")
    if re.search(r"`(?!timescale\b|default_nettype\b)[A-Za-z_]", code):
        report.complete = False
        report.diagnostics.append("Preprocessor directives/macros require preprocessing")
    if re.search(r"\b(signed|unsigned)\b", code):
        report.complete = False
        report.diagnostics.append("Signed expression sizing requires elaboration")
    free_reads = {}
    function_calls = {}
    for node in nodes:
        if node.type not in {"function_declaration", "task_declaration"}:
            continue
        name = next((text(n) for n in descendants(node) if n.type in {"function_identifier", "task_identifier"}), "anonymous")
        local = {name}
        for decl in descendants(node):
            if decl.type in {"tf_port_declaration", "tf_port_item", "variable_decl_assignment"}:
                local |= identifiers(decl)
        assignments = [a for a in report.assignments if a.scope in {f"function:{name}", f"function_global:{name}"}]
        free_reads[name] = {s for a in assignments for s in [*a.reads, *a.control_reads]} - local
        function_calls[name] = {f for f in functions if re.search(rf"\b{re.escape(f)}\s*\(", text(node).split(";", 1)[-1])}
    for _ in range(len(free_reads)):
        for name, calls in function_calls.items():
            for called in calls:
                free_reads[name].update(free_reads.get(called, set()))
    for assignment in report.assignments:
        if assignment.scope == "module" or assignment.scope.startswith('block:'):
            expanded = set(assignment.reads)
            for name, reads in free_reads.items():
                if re.search(rf"\b{re.escape(name)}\s*\(", assignment.expression):
                    expanded.update(reads)
            assignment.reads = sorted(expanded)
    report.reads = sorted({s for a in report.assignments if a.scope == "module" or a.scope.startswith('block:')
                           for s in [*a.reads, *a.control_reads]})
    report.writes = sorted({base_signal(t) for a in report.assignments if a.scope == "module" for t in a.targets})
    report.potential_writes = sorted(set(report.potential_writes))
    report.local_symbols = sorted(set(report.local_symbols))
    # Both ANSI carry-forward and non-ANSI body declarations need the same
    # boundary normalizer. Require AST evidence for the actual module header.
    header = next((n for n in nodes if n.type in {"module_ansi_header", "module_nonansi_header"}), None)
    if full_module and header is not None and not header.has_error:
        from zerorepo.rtl_impl.port_contracts import ansi_module_ports
        report.ports = [{"name": p.name, "direction": p.direction, "width": p.width} for p in ansi_module_ports(code)]
    report.diagnostics = list(dict.fromkeys(report.diagnostics))
    return report
