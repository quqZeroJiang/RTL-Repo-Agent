"""Stage6: deterministic assembly, at most one model merge, then unified verification."""
import re
from .base import BaseStageAgent
from ..schemas.compact import Code
from ..utils.compact_planning import request
from ..utils.contract_analysis import base_signal, overlaps
from ..utils.execution import PlanningBudgetExceeded
from ..utils.compiler_check import checked_analysis, require_structure
from .global_defines import ensure_header_prefix


def assembly_issues(code, skeleton, module, **compiler_options):
    from zerorepo.rtl_impl.port_contracts import ansi_module_ports
    frame = skeleton.header + '\n' + skeleton.declarations + '\nendmodule'
    issues = []
    if re.findall(r'\bmodule\s+([\w$]+)', code) != [module]:issues.append('Wrong module boundary')
    if ansi_module_ports(code) != ansi_module_ports(frame):issues.append('Interface changed during assembly')
    report = checked_analysis(code, full_module=True, **compiler_options)
    if report.syntax_check['status'] == 'fail':
        issues.append('RTL compiler rejected assembly: ' + '; '.join(report.syntax_check['errors']))
        if report.structural_status == 'unavailable':return issues, report
    require_structure(report)
    for name, sites in report.declaration_sites.items():
        if len(sites) > 1:
            # Non-ANSI "output q; reg q;" is one port plus its storage
            # declaration, not two conflicting declarations.
            port = next((p for p in ansi_module_ports(frame) if p.name == name), None)
            storage = re.search(r'\breg\b[^;]*\b' + re.escape(name) + r'\b[^;]*;', skeleton.declarations)
            non_ansi = not re.search(r'\(\s*(?:input|output|inout)\b', skeleton.header)
            if not (len(sites) == 2 and port and port.direction == 'output' and storage and non_ansi):
                issues.append(f'Duplicate shared declaration: {name}')
    owners = []
    clocks = {s: b.clock_events for b in skeleton.blocks for s in b.writes}
    for assignment in report.assignments:
        if assignment.scope != 'module':continue
        for target in assignment.targets:
            name = base_signal(target)
            if any(pid != assignment.process_id and overlaps(previous, target) for previous, pid in owners):
                issues.append(f'Multiple drivers: {name}')
            owners.append((target, assignment.process_id))
            if name in clocks and set(clocks[name]) != set(assignment.clock_events):
                issues.append(f'Clock/reset events changed: {name}')
    return list(dict.fromkeys(issues)), report


class Stage6MergeAgent(BaseStageAgent):
    stage_name = 'stage6_merge'
    system_role = ('Repair integration of the supplied RTL fragments once. Preserve the exact interface and behavior. '
                   'Return only {"code":"complete module"}. Fixed dependency implementations are forbidden.')

    def run_module(self, module, skeleton, fragments, index, **compiler_options):
        code = '\n'.join([skeleton.header, skeleton.declarations,
                           *(fragments[bid]['code'] for bid in index.block_ids), 'endmodule', ''])
        code = ensure_header_prefix(code, compiler_options.get('headers', ()))
        issues, report = assembly_issues(code, skeleton, module, **compiler_options)
        if issues:
            # One logical model merge only, including across resume. Compilation and
            # functionality belong exclusively to the configured debug backend.
            try:
                result = request(self, Code, {'module': module, 'header': skeleton.header,
                    'declarations': skeleton.declarations, 'candidate': code, 'errors': issues},
                    operation='integration_once', module=module, max_api_attempts=1)
                code = ensure_header_prefix(result.code, compiler_options.get('headers', ()))
            except PlanningBudgetExceeded:
                self.logger.warning('Single integration attempt exhausted; preserving assembled RTL for unified validation')
            issues, report = assembly_issues(code, skeleton, module, **compiler_options)
        return code, issues, report
