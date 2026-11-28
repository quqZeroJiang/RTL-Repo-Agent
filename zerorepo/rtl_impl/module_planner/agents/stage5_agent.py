"""Stage5: native compact boundaries, code-only generation, per-fragment recovery."""
from pathlib import Path
import json
import re

from .base import BaseStageAgent
from ..schemas.compact import Code, PLANNING_VERSION
from ..utils.compact_planning import request, dump, fingerprint, Issue, frame_symbols, frame_constants, boundary_summary
from ..utils.artifact_store import atomic_write_json, atomic_write_text
from ..utils.contract_analysis import base_signal
from ..utils.compiler_check import checked_analysis, require_structure


def fragment_issues(code, skeleton, block, child_interfaces=None, *, support_code='', **compiler_options):
    frame = skeleton.header + '\n' + skeleton.declarations + '\nendmodule\n'
    compile_frame = frame.rsplit('endmodule', 1)[0] + '\n' + support_code + '\nendmodule\n' if support_code else frame
    report = checked_analysis(code, module_frame=compile_frame, child_interfaces=child_interfaces, **compiler_options)
    issues = []
    if report.syntax_check['status'] == 'fail':
        issues.append(Issue(('code',), 'RTL compiler rejected fragment: ' + '; '.join(report.syntax_check['errors'])))
        if report.structural_status == 'unavailable':return issues, report
    shared = frame_symbols(frame)
    if report.structural_status != 'checked':
        # An independent compiler-proven forbidden driver is actionable even
        # when other AST facts are unknown. Missing writes/reads are not.
        forbidden = set(report.syntax_check.get('verified_writes', ())).intersection(shared) - set(block.writes)
        if forbidden:
            issues.append(Issue(('code',), 'Fragment drives another block shared signal: ' + ', '.join(sorted(forbidden))))
            return issues, report
        require_structure(report)
    outputs = {base_signal(w) for w in report.writes + report.potential_writes}
    if outputs.intersection(shared) - set(block.writes):
        issues.append(Issue(('code',), 'Fragment drives another block shared signal: ' +
                            ', '.join(sorted(outputs.intersection(shared) - set(block.writes)))))
    if set(block.writes) - outputs:
        issues.append(Issue(('code',), 'Missing shared writes: ' + ', '.join(sorted(set(block.writes) - outputs))))
    # Constants are immutable module context. Clock/reset signals already have
    # an explicit boundary in clock_events; no duplicate reads entry is needed.
    implicit_reads = frame_constants(frame) | {event.split()[-1] for event in block.clock_events}
    unexpected_reads = set(report.reads).intersection(shared) - set(block.reads) - set(block.writes) - implicit_reads
    if unexpected_reads:
        issues.append(Issue(('code',), 'Unplanned shared reads: ' + ', '.join(sorted(unexpected_reads))))
    for name in set(report.declarations).intersection(shared):
        issues.append(Issue(('code',), f'Do not redeclare shared signal {name}'))
    for assignment in report.assignments:
        if assignment.scope != 'module':continue
        if set(base_signal(w) for w in assignment.targets).intersection(shared):
            if set(assignment.clock_events) != set(block.clock_events):
                issues.append(Issue(('code',), 'Shared assignment clock/reset events differ from block boundary'))
    if re.search(r'\b(?:module|endmodule)\b', re.sub(r'//[^\n]*|/\*.*?\*/', '', code, flags=re.S)):
        issues.append(Issue(('code',), 'Return module body fragment only'))
    return issues, report


class Stage5Agent(BaseStageAgent):
    stage_name = 'stage5_codegen'
    system_role = ('Implement only the requested RTL block. Output {"code":"..."}, no planning metadata. '
                   'Use the fixed header and shared declarations without repeating them. '
                   'Read/write boundaries apply to shared signals. Private local variables and helper functions are allowed. '
                   'Respect requirement priority, reset, hold and latency. Implement this block without redesigning the module. '
                   'Requirement source_refs identify frozen original sections; use read_spec to resolve ambiguous behavior.')

    def run_module(self, task_input, partial_artifacts, module):
        skeleton = partial_artifacts['skeletons'][module]
        index = partial_artifacts['indices'][module]
        blocks = {b.id: b for b in skeleton.blocks}
        sources, requirements = partial_artifacts['sources'], partial_artifacts['requirements']
        completed = {}
        frame = {'header': skeleton.header, 'declarations': skeleton.declarations}
        for bid in index.block_ids:
            block = blocks[bid]
            # Immediate dependencies only; other fragments remain available through read_context.
            dependencies = {d: {'block': dump(blocks[d]), 'code': completed[d]['code']}
                            for d in block.depends_on}
            # Elaboration needs transitive helpers too; this support code is
            # local compiler input, not extra model-visible planning context.
            support_ids = set()
            def include_dependencies(bid):
                for d in blocks[bid].depends_on:
                    if d not in support_ids:
                        support_ids.add(d)
                        include_dependencies(d)
            include_dependencies(bid)
            support_code = '\n'.join(v['code'] for d,v in completed.items() if d in support_ids)
            context = {**sources.relevant(requirements, block.requirement_refs, include_original=False), **frame,
                       'block': dump(block), 'direct_dependencies': dependencies,
                       'child_interfaces': partial_artifacts['interfaces_for'][module],
                       'fixed_boundary': boundary_summary(partial_artifacts['boundary'])}
            key = fingerprint({'version': PLANNING_VERSION, 'context': context,
                               'model': self.llm_client.executor.model})
            path = Path(self.output_root) / f'generate/fragments/{module}/{bid}.v'
            state_path = path.with_suffix('.json')
            saved = json.loads(state_path.read_text()) if state_path.exists() else None
            if saved and saved['input_fingerprint'] == key:
                if not path.is_file() or fingerprint(path.read_text()) != saved['code_fingerprint']:
                    raise ValueError(f'Fragment checkpoint modified: {path}')
                code = path.read_text()
                observed = saved['observed']
            else:
                evidence = {}
                def validate(candidate):
                    issues, report = fragment_issues(candidate.code, skeleton, block,
                        partial_artifacts['child_port_interfaces'],
                        support_code=support_code,
                        interfaces=partial_artifacts['interfaces_for'][module],
                        include_dirs=partial_artifacts.get('compiler_include_dirs', ()),
                        headers=partial_artifacts.get('compiler_headers', ()),
                        evidence_dir=Path(self.output_root) / f'generate/metadata/compiler/{module}/{bid}')
                    evidence['observed'] = {'reads': report.reads, 'writes': report.writes,
                        'declarations': list(report.declarations), 'syntax_check': report.syntax_check,
                        'structural_status': report.structural_status, 'diagnostics': report.diagnostics}
                    return issues
                result = request(self, Code, context, operation=f'fragment_{bid}', module=module,
                    validate=validate, code_only=True,
                    repair_context=lambda candidate, scope: context,
                    images=sources.image_paths([sid for r in requirements if r.id in block.requirement_refs for sid in r.source_refs]))
                code = result.code
                observed = evidence['observed']
                atomic_write_text(path, code)
                atomic_write_json(state_path, {'version': PLANNING_VERSION, 'input_fingerprint': key,
                    'code_fingerprint': fingerprint(code), 'block_id': bid, 'observed': observed})
            completed[bid] = {'code': code, 'path': str(path), 'code_fingerprint': fingerprint(code), 'observed': observed}
            self.compact_fragment_completed(module, bid, completed[bid])
        return completed
