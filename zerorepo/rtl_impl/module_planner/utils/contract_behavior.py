"""Finite, deterministic behavioral checks compiled from expected relationships."""
from __future__ import annotations

import random
import re
import shutil
import subprocess
import time
import os
import signal
from pathlib import Path

from ..schemas.generation_contracts import ContractCheckItem
from .artifact_store import atomic_write_text
from .contract_analysis import analyze_rtl, base_signal, bit_interval, support_interfaces


def _run_tool(command, *, cwd, timeout, log):
    process = subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, start_new_session=True)
    try:
        output, _ = process.communicate(timeout=timeout)
    except BaseException:
        # The Verilator driver launches make/compiler children. End the whole
        # owned group on timeout/cancellation, then propagate cancellation.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        output, _ = process.communicate()
        atomic_write_text(log, output or "")
        raise
    atomic_write_text(log, output or "")
    return subprocess.CompletedProcess(command, process.returncode, stdout=output or "", stderr="")


def expression_names(expression):
    clean = re.sub(r"(?:\d+)?'[sS]?[bBoOdDhH][0-9a-fA-F_xXzZ?]+|'[01xXzZ]", "", expression)
    return set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_$]*\b", clean))


def validate_expression(expression, known):
    if not expression or re.search(r"[;`\"\\\n\r$]", expression) or "//" in expression or "/*" in expression:
        raise ValueError("Expected expression contains unsupported syntax")
    if re.search(r"\b\w+\s*\(", expression):
        raise ValueError("Function calls are outside the expression template")
    names = expression_names(expression)
    if names - set(known):
        raise ValueError(f"Unbound expression symbols: {sorted(names - set(known))}")
    # A restricted expression parser avoids tree-sitter's ambiguity between a
    # concatenation and an increment lvalue. No expression is Python-evaluated.
    token_re = re.compile(r"\s*(?:(?:\d+)?'[sS]?[bBoOdDhH][0-9a-fA-F_xXzZ?]+|'[01xXzZ]|\d+|[A-Za-z_][\w$]*|<<<|>>>|===|!==|<<|>>|<=|>=|==|!=|&&|\|\||~\^|\^~|~&|~\||[+*/%<>&|^!~?:,{}()\[\]-])")
    tokens, pos = [], 0
    while pos < len(expression.rstrip()):
        match = token_re.match(expression, pos)
        if match is None:
            raise ValueError("Unsupported expression token")
        tokens.append(match[0].strip())
        pos = match.end()
    index = 0
    binary = {"||":1,"&&":2,"|":3,"^":4,"~^":4,"^~":4,"&":5,
              "==":6,"!=":6,"===":6,"!==":6,"<":7,"<=":7,">":7,">=":7,
              "<<":8,">>":8,"<<<":8,">>>":8,"+":9,"-":9,"*":10,"/":10,"%":10}
    def take(value):
        nonlocal index
        if index >= len(tokens) or tokens[index] != value:
            raise ValueError(f"Expected expression token {value}")
        index += 1
    def parse(minimum=0):
        nonlocal index
        if index >= len(tokens):
            raise ValueError("Incomplete expression")
        token = tokens[index]
        index += 1
        if token in {"+","-","!","~","&","|","^","~&","~|","~^","^~"}:
            parse(11)
        elif token == "(":
            parse()
            take(")")
        elif token == "{":
            parse()
            while index < len(tokens) and tokens[index] == ",":
                index += 1
                parse()
            take("}")
        elif not (re.fullmatch(r"[A-Za-z_][\w$]*|\d+|(?:\d+)?'[sS]?[bBoOdDhH][0-9a-fA-F_xXzZ?]+|'[01xXzZ]", token)):
            raise ValueError("Invalid expression operand")
        while index < len(tokens) and tokens[index] == "[":
            index += 1
            if index >= len(tokens) or not tokens[index].isdigit():
                raise ValueError("Only constant bit selects are supported")
            index += 1
            if index < len(tokens) and tokens[index] == ":":
                index += 1
                if index >= len(tokens) or not tokens[index].isdigit():
                    raise ValueError("Only constant part selects are supported")
                index += 1
            take("]")
        while index < len(tokens) and tokens[index] in binary and binary[tokens[index]] >= minimum:
            precedence = binary[tokens[index]]
            index += 1
            parse(precedence + 1)
        if minimum == 0 and index < len(tokens) and tokens[index] == "?":
            index += 1
            parse()
            take(":")
            parse()
    parse()
    if index != len(tokens):
        raise ValueError("Trailing expression syntax")
    return names


def relation_issues(relation, bundle):
    symbols = {s.name: s for s in bundle.symbols}
    for expression in (relation.target, relation.expression, relation.guard, relation.applies_when, relation.reset_value):
        for name, a, b in re.findall(r'([A-Za-z_][\w$]*)\[(\d+)(?::(\d+))?\]', expression):
            width = _width(symbols[name].width) if name in symbols else None
            if width is not None and max(int(a), int(b or a)) >= width:
                raise ValueError(f"Expected bit select exceeds bound width: {name}[{a}{':' + b if b else ''}]")
    validate_expression(relation.applies_when, symbols)
    target = base_signal(relation.target)
    if relation.kind == "invariant":
        validate_expression(relation.expression, symbols)
        validate_expression(relation.guard, symbols)
        return
    if not re.fullmatch(r"[A-Za-z_][\w$]*(?:\[\d+(?::\d+)?\])?", relation.target):
        raise ValueError("Relationship target must be a bound signal or constant bit slice")
    if target not in symbols:
        raise ValueError(f"Unknown relationship target {target}")
    names = validate_expression(relation.expression, symbols)
    validate_expression(relation.guard, symbols)
    if relation.kind == "combinational" and target in (names | expression_names(relation.guard) | expression_names(relation.applies_when)):
        raise ValueError("A combinational reference cannot depend on its own checked output")
    if relation.kind == "state_update":
        if relation.clock not in symbols:
            raise ValueError("State relationship needs an explicitly bound clock")
        if relation.reset_kind != "none":
            if relation.reset not in symbols or not relation.reset_value:
                raise ValueError("Reset relationship needs a bound reset and expected value")
            validate_expression(relation.reset_value, symbols)
    if relation.permutation and relation.expression != permutation_expression(relation, bundle):
        raise ValueError("Expression disagrees with the layout-derived permutation")


def permutation_expression(relation, bundle):
    """Compile cyclic row/column wiring for any fixed packed matrix layout."""
    symbols = {s.name: s for s in bundle.symbols}
    permutation = relation.permutation
    source, target = symbols.get(permutation.source), symbols.get(relation.target)
    if relation.kind != "combinational" or not source or not target or not source.layout or not target.layout:
        raise ValueError("Permutation needs whole bound source/target matrices with explicit layouts")
    a, b = source.layout, target.layout
    if (a.rows, a.columns, a.element_bits) != (b.rows, b.columns, b.element_bits):
        raise ValueError("Permutation source/target shapes differ")
    if any(_width(s.width) != s.layout.rows * s.layout.columns * s.layout.element_bits for s in (source, target)):
        raise ValueError("Permutation layout shape disagrees with the signal width")
    count = a.rows if permutation.axis == "rows" else a.columns
    if len(permutation.offsets) != count:
        raise ValueError("One explicit left rotation offset is required per selected axis")
    def low(layout, row, column):
        index = row * layout.columns + column if layout.order == "row_major" else column * layout.rows + row
        if layout.first_element == "msb":
            index = layout.rows * layout.columns - 1 - index
        return index * layout.element_bits
    elements = []
    for row in range(b.rows):
        for column in range(b.columns):
            sr = (row + permutation.offsets[column]) % a.rows if permutation.axis == "columns" else row
            sc = (column + permutation.offsets[row]) % a.columns if permutation.axis == "rows" else column
            bit = low(a, sr, sc)
            elements.append((low(b, row, column), f"{source.name}[{bit+a.element_bits-1}:{bit}]"))
    return "{" + ", ".join(value for _, value in sorted(elements, reverse=True)) + "}"


def _width(width):
    if width.isdigit():
        return int(width)
    match = re.fullmatch(r"\s*(\d+)\s*:\s*(\d+)\s*", width)
    return abs(int(match[1]) - int(match[2])) + 1 if match else None


def _replace(expression, names, *, prefix="dut", snapshots=None):
    snapshots = snapshots or {}
    # Substitute tokens, leaving the base and digits of sized literals intact.
    literal = r"(?:\d+)?'[sS]?[bBoOdDhH][0-9a-fA-F_xXzZ?]+|'[01xXzZ]"
    def replace(match):
        token = match[0]
        if "'" in token:
            return token
        if token in snapshots:
            return snapshots[token]
        return f"{prefix}.{token}" if token in names else token
    return re.sub(literal + r"|\b[A-Za-z_][A-Za-z0-9_$]*\b", replace, expression)


def _support_dependencies(observed, paths):
    """Compile the actual instance closure, excluding unrelated candidates.

    Include search directories remain available separately. Missing children are
    still diagnosed by AST analysis/elaboration; no substitute module is made.
    """
    from zerorepo.rtl_impl.rtl_kg.rtl_file_graph_builder import strip_comments_keep_len
    sources, modules = {}, {}
    for value in paths:
        path = Path(value).resolve()
        if not path.is_file():
            continue
        code = path.read_text()
        sources[path] = code
        for name in re.findall(r"\bmodule\s+([A-Za-z_][\w$]*)", strip_comments_keep_len(code)):
            modules.setdefault(name, set()).add(path)
    pending = [i['module'] for i in observed.instances]
    selected = set()
    while pending:
        for path in modules.get(pending.pop(), ()):
            if path in selected:
                continue
            selected.add(path)
            child = analyze_rtl(sources[path], full_module=True)
            pending.extend(i['module'] for i in child.instances)
    return sorted(selected)


def run_behavior_checks(bundle, code, root, *, phase, support_files=(), timeout=120,
                        vectors=128, cycles=32, seed=0, satisfied_assumptions=()):
    """One build per module batch. Compilation/tool failure is never a DUT pass."""
    items, eligible = [], []
    symbols = {s.name: s for s in bundle.symbols}
    satisfied = set(satisfied_assumptions)
    observed = analyze_rtl(code, full_module=True, child_interfaces=support_interfaces(support_files))
    ports = observed.ports
    tool = shutil.which("verilator")
    available = set(observed.writes) | {p["name"] for p in ports if p["direction"] == "input"}
    for task in bundle.tasks:
        for relation in task.relations:
            item = ContractCheckItem(id=relation.id, status="unknown", method="simulation",
                message="", task_id=task.task_id, obligation_id=relation.obligation_id,
                source_refs=relation.source_refs,
                expected=f"{relation.target or 'invariant'}: {relation.expression}; guard={relation.guard}; applies_when={relation.applies_when}")
            sites = [a for a in observed.assignments if relation.target and any(
                base_signal(target) == base_signal(relation.target) for target in a.targets)]
            if sites:
                item.line = sites[0].line
                item.actual = "; ".join(f"line {a.line}: {a.expression}" for a in sites)
            try:
                relation_issues(relation, bundle)
                if set(relation.assumptions) - satisfied:
                    item.message = "Unfulfilled assumptions; no unconstrained simulation performed"
                elif observed.analysis_mode != "ast" or any("Preprocessor" in d or "Child interface unavailable" in d or "Signed expression" in d or "ambiguity" in d or "Unresolved single-port" in d for d in observed.diagnostics):
                    item.message = "Incomplete preprocessing/elaboration or missing child implementations"
                elif re.search(r"\$(?!clog2\b|bits\b|signed\b|unsigned\b)", code):
                    item.message = "DUT system tasks require a dedicated simulation environment"
                elif (expression_names(relation.expression) | expression_names(relation.guard) | expression_names(relation.applies_when)
                      | ({base_signal(relation.target)} if relation.target else set())) - available:
                    item.message = "Relationship depends on an undriven or not-yet-generated signal"
                elif relation.kind == "state_update" and relation.reset_kind == "none":
                    item.message = "Initial state is unspecified; sequential simulation requires reset or an explicit initial-state environment"
                elif tool is None:
                    item.status, item.message = "skipped", "Verilator unavailable"
                elif any(p["direction"] not in {"input", "output"} or _width(p["width"]) is None for p in ports):
                    item.message = "Parameterized/inout/unresolved interface requires elaboration"
                elif any(_width(symbols[n].width) is None for n in
                         expression_names(relation.expression) | expression_names(relation.guard) | expression_names(relation.applies_when)
                         | expression_names(relation.reset_value) | ({base_signal(relation.target)} if relation.target else set())):
                    item.message = "Relationship width is unresolved"
                else:
                    eligible.append((relation, item))
            except ValueError as exc:
                item.message = str(exc)
            items.append(item)
    if not eligible:
        return items, []
    clocks = {(r.clock, r.edge) for r, _ in eligible if r.kind == "state_update"}
    if len(clocks) > 1:
        for _, item in eligible:
            item.message = "Multiple clock domains require a dedicated temporal harness"
        return items, []
    clock, edge = next(iter(clocks), ("", "posedge"))
    directory = Path(root)
    directory.mkdir(parents=True, exist_ok=True)
    rtl = directory / f"{bundle.module}.sv"
    tb = directory / "contract_tb.sv"
    atomic_write_text(rtl, code)
    names = set(symbols)
    declarations, connections = [], []
    inputs = []
    for port in ports:
        name, width = port["name"], _width(port["width"])
        declarations.append(f"logic [{width-1}:0] {name};")
        connections.append(f".{name}({name})")
        if port["direction"] == "input":
            inputs.append((name, width))
    # Every expected expression is evaluated against pre-edge snapshots. Outputs
    # are compared after NBA settlement, independent of the DUT assignment style.
    snapshots = {}
    for index, name in enumerate(sorted(names)):
        width = _width(symbols[name].width)
        if width:
            snapshots[name] = f"snap_{index}"
            declarations.append(f"logic [{width-1}:0] snap_{index};")
    for index, (r, _) in enumerate(eligible):
        width = _width(symbols[base_signal(r.target)].width) if r.target else 1
        interval = bit_interval(r.target)
        if interval is not None:
            width = interval[1] - interval[0] + 1
        declarations.extend([f"logic [{width-1}:0] expected_{index};", f"logic applicable_{index};",
                             f"integer failures_{index}=0;", f"integer checks_{index}=0;"])
    def failure(index, relation, condition, *, pre_edge=False):
        dependencies = expression_names(relation.expression) | expression_names(relation.guard) | expression_names(relation.applies_when)
        dependencies |= {base_signal(relation.target)} if relation.target else set()
        dependencies |= {relation.reset} if relation.reset else set()
        dependencies = sorted(dependencies)
        fmt = ' '.join(f'{name}=%h' for name in dependencies)
        values = ', '.join(snapshots[name] if pre_edge else f'dut.{name}' for name in dependencies)
        witness = f'$display("CONTRACT_WITNESS {index} {fmt}"{", " + values if values else ""});'
        return f'if ({condition}) begin if (failures_{index} == 0) {witness} failures_{index}++; end'
    body = [f"{name} = {width}'h0;" for name, width in inputs]
    if clock:
        body.append(f"{clock} = {0 if edge == 'posedge' else 1};")
    body.append("#2;")
    resets = {}
    input_names = {name for name, _ in inputs}
    for relation, _ in eligible:
        if relation.reset_kind != "none" and relation.reset in input_names:
            resets.setdefault(relation.reset, relation.reset_active)
    for reset, active in resets.items():
        body.extend([f"{reset} = 1'b{1-active};", "#2;", f"{reset} = 1'b{active};", "#2;",
                     f"{reset} = 1'b{1-active};", "#2;"])
    rng = random.Random(seed)
    controls = [name for name, width in inputs if width == 1 and name != clock]
    rounds = max(vectors + 4, cycles + 4 if clocks else 0)
    # Keep reference expressions single-copy. Unrolling them for every input
    # makes even a finite truth table produce huge HDL/C++ and false timeouts.
    body.extend([f"for (integer step = 0; step < {rounds}; step++) begin", "case (step)"])
    for step in range(rounds):
        body.append(f"{step}: begin")
        for name, width in inputs:
            if name == clock:
                continue
            value = [0, (1 << width)-1, 1, 1 << (width-1)][step] if step < 4 else rng.getrandbits(width)
            if width == 1 and step >= 4 and step-4 < min(1 << len(controls), 64):
                value = ((step-4) >> controls.index(name)) & 1
            body.append(f"{name} = {width}'h{value:x};")
        body.append("end")
    body.extend(["endcase", "#2;"])
    for index, (r, _) in enumerate(eligible):
        if r.kind in {"combinational", "invariant"}:
            expression = _replace(r.expression, names)
            guard = _replace(r.guard, names)
            applicable = _replace(r.applies_when, names)
            guard = f"({applicable}) && ({guard})"
            if r.kind == "invariant":
                body.append(f"if ({guard}) begin checks_{index}++; {failure(index, r, f'!({expression})')} end")
            else:
                body.append(f"expected_{index} = ({expression});")
                body.append(f"if ({guard}) begin checks_{index}++; {failure(index, r, f'dut.{r.target} !== expected_{index}')} end")
        elif r.reset_kind == "asynchronous":
            reset = f"dut.{r.reset} == 1'b{r.reset_active}"
            mismatch = f'dut.{r.target} !== ({_replace(r.reset_value, names)})'
            body.append(f"if (step < {cycles + 4} && ({_replace(r.applies_when, names)}) && ({reset})) begin checks_{index}++; {failure(index, r, mismatch)} end")
    if clock:
        body.append(f"if (step < {cycles + 4}) begin")
        needed = set()
        for r, _ in eligible:
            if r.kind == "state_update":
                needed |= expression_names(r.expression) | expression_names(r.guard) | expression_names(r.applies_when) | {base_signal(r.target)}
                needed |= expression_names(r.reset_value) if r.reset_value else set()
                needed |= {r.reset} if r.reset else set()
        for name in sorted(needed):
            body.append(f"{snapshots[name]} = dut.{name};")
        for index, (r, _) in enumerate(eligible):
            if r.kind != "state_update":
                continue
            expr = _replace(r.expression, names, snapshots=snapshots)
            guard = _replace(r.guard, names, snapshots=snapshots)
            target = _replace(r.target, names, snapshots=snapshots)
            body.append(f"applicable_{index} = ({_replace(r.applies_when, names, snapshots=snapshots)});")
            expr = f"({guard}) ? ({expr}) : ({target})"
            if r.reset_kind != "none":
                expr = f"(dut.{r.reset} == 1'b{r.reset_active}) ? ({_replace(r.reset_value, names, snapshots=snapshots)}) : ({expr})"
            body.append(f"expected_{index} = {expr};")
        body.extend([f"{clock} = {1 if edge == 'posedge' else 0};", "#2;"])
        for index, (r, _) in enumerate(eligible):
            if r.kind == "state_update":
                body.append(f"if (applicable_{index}) begin checks_{index}++; {failure(index, r, f'dut.{r.target} !== expected_{index}', pre_edge=True)} end")
        body.extend([f"{clock} = {0 if edge == 'posedge' else 1};", "#2;", "end"])
    body.append("end")
    for index, _ in enumerate(eligible):
        body.append(f'$display("CONTRACT_RESULT {index} %0d %0d", checks_{index}, failures_{index});')
    body.append("$finish;")
    atomic_write_text(tb, "`timescale 1ns/1ps\nmodule contract_tb;\n" + "\n".join(declarations)
        + f"\n{bundle.module} dut({', '.join(connections)});\ninitial begin\n" + "\n".join(body) + "\nend\nendmodule\n")
    started = time.monotonic()
    errors = []
    try:
        # Finite batches run only a few hundred vectors. Favor compile latency
        # over simulator optimization, with bounded compiler parallelism.
        cmd = [tool, "--binary", "--timing", "--assert", "--sv", "-Wno-fatal", "-j", "2", "-CFLAGS", "-O0", "--top-module", "contract_tb",
               "--Mdir", str((directory / "obj_dir").resolve()), "-o", "contract_sim", str(tb.resolve()), str(rtl.resolve()),
               *[f"-I{parent}" for parent in sorted({str(Path(p).resolve().parent) for p in support_files})],
               *[str(p) for p in _support_dependencies(observed, support_files)]]
        built = _run_tool(cmd, cwd=directory, timeout=timeout, log=directory / "build.log")
        if built.returncode:
            raise RuntimeError("Behavioral harness compilation failed; inspect build.log")
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            raise TimeoutError("Behavioral batch timeout")
        ran = _run_tool([str((directory / "obj_dir/contract_sim").resolve())], cwd=directory,
                        timeout=remaining, log=directory / "simulation.log")
        results = {int(i): (int(n), int(f)) for i, n, f in re.findall(r"CONTRACT_RESULT (\d+) (\d+) (\d+)", ran.stdout)}
        if ran.returncode:
            raise RuntimeError("Behavioral harness execution failed")
        for index, (_, item) in enumerate(eligible):
            count, failed = results.get(index, (0, 0))
            item.status = "fail" if failed else "pass" if count else "unknown"
            item.message = f"Finite two-state simulation: {count} checks, {failed} mismatches; not a proof"
            witness = re.search(rf'^CONTRACT_WITNESS {index} (.+)$', ran.stdout, re.M)
            if witness:
                item.message += '; first sample: ' + witness[1]
    except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
        for _, item in eligible:
            item.status, item.message = "unknown", errors[-1]
    return items, errors
