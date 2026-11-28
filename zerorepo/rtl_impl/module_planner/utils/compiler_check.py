"""Compiler syntax evidence for planning; never compile reference implementations."""
from pathlib import Path
import hashlib
import re
import shutil
import tempfile
from xml.etree import ElementTree as ET

from .artifact_store import atomic_write_json
from .local_repair import fingerprint
from zerorepo.rtl_impl.planning_version import PlanningEnvironmentError


def compiler_binary():
    from zerorepo.experiments.config import toolchain_bin
    directory = toolchain_bin({})
    tool = shutil.which('verilator') or str(Path(directory) / 'verilator')
    if not directory or not Path(tool).is_file():
        raise PlanningEnvironmentError('Required RTL compiler Verilator is unavailable')
    return tool


def check_compiler(code, *, interfaces=None, include_dirs=(), headers=(), evidence_dir=None, timeout=60,
                   first_body_line=1):
    """Return real compiler evidence and source-index groups from its XML AST.

    Child bodies are interface-only stubs. Warnings are not failures. Compiler
    crashes, unsupported options, missing resources and deadlines interrupt the
    environment; these must never become requests to rewrite the candidate.
    """
    from zerorepo.experiments.realbench import compile_command
    tool = compiler_binary()
    include_dirs = [str(Path(p).resolve()) for p in include_dirs]
    inputs = {}
    for raw in headers:
        p = next((Path(d) / raw for d in include_dirs if (Path(d) / raw).is_file()), None)
        if p is None or Path(raw).name != raw:
            raise PlanningEnvironmentError(f'Frozen public header unavailable: {raw}')
        inputs[raw] = hashlib.sha256(p.read_bytes()).hexdigest()
    source = ''.join(f'`include "{h}"\n' for h in headers) + code
    clean = re.sub(r'//[^\n]*|/\*.*?\*/', '', code, flags=re.S)
    match = re.search(r'\bmodule\s+([\w$]+)', clean)
    top = match[1] if match else '__missing_top__'
    stubs = '\n'.join(value for name, value in (interfaces or {}).items() if name != top)
    key = fingerprint({'source': source, 'interfaces': stubs, 'headers': inputs,
                       'includes': include_dirs, 'first_body_line': first_body_line,
                       'tool': tool, 'tool_stat': Path(tool).stat().st_mtime_ns})
    temporary = tempfile.TemporaryDirectory(prefix='rtl-compiler-check-') if evidence_dir is None else None
    work = (Path(temporary.name) if temporary else Path(evidence_dir) / key).resolve()
    work.mkdir(parents=True, exist_ok=True)
    # Each directory holds an immutable candidate and compiler invocation. No
    # failed/timeout result is cached as a deterministic functional verdict.
    candidate = work / 'candidate.sv'
    candidate.write_text(source)
    stub = work / 'interfaces.sv'
    stub.write_text(stubs)
    xml = work / 'compiler.xml'
    cmd = [tool, '--xml-only', '--xml-output', str(xml), '--Mdir', str(work / 'obj'),
           '--sv', '--timing', '-Wno-fatal', '--top-module', top,
           *(f'-I{d}' for d in include_dirs), str(candidate)]
    if stubs.strip():cmd.append(str(stub))
    result = {'status': 'tool_error', 'net_select_groups': [], 'source_fingerprint': fingerprint(code),
              'header_fingerprints': inputs, 'evidence_directory': str(work) if not temporary else None}
    try:
        try:execution = compile_command(cmd, work, timeout, work / 'compile.log')
        except (OSError, ValueError) as exc:
            raise PlanningEnvironmentError(f'RTL compiler could not start: {exc}') from exc
        result['execution'] = execution
        text = execution['stderr'] + '\n' + execution['stdout']
        errors = re.findall(r'^%Error(?:-[^:\s]+)?:.*$', text, re.M)
        resource_error = re.search(r'(?im)^%Error.*(?:Cannot find include|Cannot find file (?!containing module)|Unsupported:|Unknown option|Invalid option|Internal Error|Internal fault)', text)
        if execution['timed_out'] or execution['exit_code'] < 0 or resource_error:
            raise PlanningEnvironmentError('RTL compiler environment interrupted: ' +
                ('timeout' if execution['timed_out'] else text[-2000:]))
        if execution['exit_code'] != 0 or errors:
            if not errors:
                raise PlanningEnvironmentError('RTL compiler exited without a source diagnostic: ' + text[-2000:])
            result.update(status='fail', errors=errors)
            return result
        try:root = ET.parse(xml).getroot()
        except (OSError, ET.ParseError) as exc:
            raise PlanningEnvironmentError(f'RTL compiler structural evidence unavailable: {exc}') from exc
        if root.tag != 'verilator_xml' or not any(m.get('name') == top for m in root.findall('./netlist/module')):
            raise PlanningEnvironmentError('RTL compiler evidence does not contain the target module')
        try:
            writes = compiler_writes(root, top, candidate, first_body_line + len(headers))
            selects = net_select_groups(root, candidate, source, len(source.encode()) - len(code.encode()))
        except (ValueError, IndexError, KeyError, TypeError) as exc:
            raise PlanningEnvironmentError(f'Unsupported compiler structural evidence: {exc}') from exc
        result.update(status='pass', errors=[], verified_writes=writes, net_select_groups=selects)
        return result
    except PlanningEnvironmentError as exc:
        result['environment_error'] = str(exc)
        raise
    finally:
        atomic_write_json(work / 'result.json', result)
        if temporary:temporary.cleanup()


def net_select_groups(root, candidate, source, prefix_bytes):
    """Locations of nested net bit selects, established by the compiler AST.

    The Tree-sitter view can combine these indices into a concatenation while
    mapping all extracted spans back to the unchanged, compiler-checked RTL.
    No regex infers assignments, reads or write ownership.
    """
    raw = source.encode()
    lines = [0]
    for n, c in enumerate(raw):
        if c == 10:lines.append(n + 1)
    file_ids = {n.get('id') for n in root.findall('./files/file') if n.get('filename') == str(candidate)}
    def location(node):
        fields = node.get('loc', '').split(',')
        if len(fields) != 5 or fields[0] not in file_ids:return None
        return lines[int(fields[1])-1] + int(fields[2])-1
    groups = set()
    parents = {c:p for p in root.iter() for c in p}
    for node in root.iter('arraysel'):
        parent = parents.get(node)
        if parent is not None and parent.tag == 'arraysel' and parent[0] is node:
            continue  # Handle the maximal chain once, including read indices.
        starts = []
        while node.tag == 'arraysel' and len(node) == 2:
            pos = location(node)
            if pos is None or raw[pos:pos+1] != b'[':break
            starts.append(pos-prefix_bytes)
            node = node[0]
        if node.tag == 'varref' and len(starts) > 1 and min(starts) >= 0:
            groups.add(tuple(sorted(starts)))
    return [list(g) for g in sorted(groups)]


def compiler_writes(root, top, candidate, first_line):
    """Positive module-scope write facts; never claim complete read coverage."""
    module = next((m for m in root.findall('./netlist/module') if m.get('name') == top), None)
    names = set()
    file_ids = {n.get('id') for n in root.findall('./files/file') if n.get('filename') == str(candidate)}
    def targets(node):
        if node.tag == 'varref':names.add(node.get('name'))
        elif node.tag in {'arraysel', 'sel'} and len(node):targets(node[0])
        elif node.tag == 'concat':
            for c in node:targets(c)
    def walk(node):
        if node.tag in {'func', 'task', 'instance'}:return
        loc = node.get('loc', '').split(',')
        if (node.tag in {'contassign', 'assign', 'assigndly'} and len(node) == 2
                and len(loc) == 5 and loc[0] in file_ids and int(loc[1]) >= first_line):
            targets(node[-1])
        for c in node:walk(c)
    if module is not None:walk(module)
    return sorted(n for n in names if n)


def checked_analysis(code, *, module_frame='', full_module=False, child_interfaces=None,
                     interfaces=None, include_dirs=(), headers=(), evidence_dir=None):
    """Compile original RTL, then require reliable AST structure for boundaries."""
    from .contract_analysis import analyze_rtl
    report = analyze_rtl(code, module_frame=module_frame, full_module=full_module,
                         child_interfaces=child_interfaces)
    prefix = '' if full_module else module_frame.strip().rsplit('endmodule', 1)[0].rstrip() + '\n'
    source = code if full_module else prefix + code + '\nendmodule\n'
    if interfaces is None:
        # Direct users can supply port contracts. The Runner supplies complete
        # registered headers, preserving parameter and non-ANSI declarations.
        interfaces = {}
        for name, ports in (child_interfaces or {}).items():
            declarations = []
            for p in ports:
                width = str(p.get('width', '1'))
                width = '' if width in {'', '1'} else width if width.startswith('[') else f'[{width}]'
                declarations.append(f'{p["direction"]} {width} {p["name"]}')
            interfaces[name] = f'module {name}(' + ','.join(declarations) + '); endmodule'
    result = check_compiler(source, interfaces=interfaces, include_dirs=include_dirs,
                            headers=headers, evidence_dir=evidence_dir, first_body_line=prefix.count('\n')+1)
    report.syntax_check = {k:v for k,v in result.items() if k != 'execution'}
    broken = report.analysis_mode != 'ast' or any('AST contains ERROR' in d for d in report.diagnostics)
    if result['status'] == 'pass' and broken and result['net_select_groups']:
        report = analyze_rtl(code, module_frame=module_frame, full_module=full_module,
            child_interfaces=child_interfaces, net_select_groups=result['net_select_groups'])
        report.syntax_check = {k:v for k,v in result.items() if k != 'execution'}
        report.diagnostics.append('Compiler validated original RTL; compiler-located array indices disambiguated for AST extraction')
        broken = report.analysis_mode != 'ast' or any('AST contains ERROR' in d for d in report.diagnostics)
    report.structural_status = 'unavailable' if broken else 'checked'
    if result['evidence_directory']:
        atomic_write_json(Path(result['evidence_directory']) / 'analysis.json', report.model_dump(mode='json'))
    return report


def require_structure(report):
    if report.syntax_check['status'] == 'pass' and report.structural_status != 'checked':
        raise PlanningEnvironmentError('Compiler accepted RTL, but structural extraction is unavailable; '
            'candidate retained, no model correction requested. ' + '; '.join(report.diagnostics))
