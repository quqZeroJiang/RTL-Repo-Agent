"""Stage3: one shared frame, minimal block boundaries, child interfaces first."""
from pathlib import Path
from .base import BaseStageAgent
from ..schemas.compact import Skeleton, ModuleBody
from ..utils.compact_planning import request, dump, skeleton_issues, boundary_summary, Issue
from ..utils.compiler_check import check_compiler


class Stage3Agent(BaseStageAgent):
    stage_name = 'stage3_module_skeletons'
    system_role = ('Design a single module skeleton: opening Verilog header, shared declarations, and implementation blocks. '
                   'Do not implement behavior or include endmodule. For non-ANSI headers include port declarations in header. '
                   'Blocks use identifier-only reads/writes, unique shared write ownership and explicit dependencies. '
                   'Constants and ROM tables can be combinational or constant, without clock/reset/commit machinery. '
                   'Shared localparams must include their complete values; never declare an empty ROM placeholder. '
                   'Keep private lookup functions and their tables wholly in their implementation block. '
                   'Only actual sequential blocks need clock_events. Private function/loop locals need no shared declarations. '
                   'When fixed_interface is supplied, the program supplies the header: return declarations and blocks only. '
                   'Public macro headers are supplied verbatim and are read-only; never generate or redefine them. '
                   'Reference names declared with `define using a backtick (for example `BD_SIZE), not as bare parameters. '
                   'For non-ANSI output ports, a single reg declaration is allowed when procedural storage is needed. '
                   'Fixed dependencies are instantiated, never generated. Keep each goal to one short sentence.')

    def run_module(self, task_input, partial_artifacts, module):
        sources, requirements = partial_artifacts['sources'], partial_artifacts['requirements']
        relevant = sources.relevant(requirements, module.requirement_refs)
        interface = partial_artifacts['interface']
        context = {**relevant, 'module': dump(module), 'fixed_interface': interface,
                   'child_interfaces': {**partial_artifacts['child_interfaces'], **partial_artifacts['boundary'].get('dependency_interfaces', {})},
                   'fixed_boundary': boundary_summary(partial_artifacts['boundary']),
                   'internal_responsibilities': partial_artifacts.get('responsibilities', {})}
        if task_input.rtl_flow == 'module':
            # Read the original frozen files, never ask the model to reconstruct
            # macro definitions from prose or create substitute parameters.
            context['public_headers'] = {name: (Path(self.output_root) / 'generate/rtl' / name).read_text()
                for name in partial_artifacts['boundary'].get('fixed_headers', [])}
        def repair(candidate, scope):
            if task_input.rtl_flow == 'module' and scope == [('declarations',)]:
                return {k: context[k] for k in ('module', 'requirements', 'fixed_interface',
                        'child_interfaces', 'public_headers')}
            targets = [candidate['blocks'][p[1]] for p in scope if len(p) == 2 and p[0] == 'blocks']
            if not targets:return context
            refs = list(dict.fromkeys(r for b in targets for r in b.get('requirement_refs', [])))
            deps = {d for b in targets for d in b.get('depends_on', [])}
            signals = {s for b in targets for s in b.get('reads', []) + b.get('writes', [])}
            return {**sources.relevant(requirements, refs), 'module': module.name,
                'fixed_interface': interface, 'header': candidate.get('header', ''),
                'declarations': candidate.get('declarations', ''),
                'related_blocks': [b for b in candidate['blocks'] if b.get('id') in deps or
                    signals.intersection(b.get('writes', []))],
                'child_interfaces': context['child_interfaces'],
                'fixed_boundary': boundary_summary(partial_artifacts['boundary'])}
        def materialize(body):
            return Skeleton(header=interface.rsplit('endmodule', 1)[0].strip(), **dump(body)) if interface else body
        def validate(body):
            skeleton = materialize(body)
            if task_input.rtl_flow == 'module':
                # The frozen interface/dependencies were checked before Stage1.
                # A compiler error here belongs to model-generated declarations,
                # and must be corrected before they become a saved shared frame.
                checked = check_compiler(skeleton.header + '\n' + skeleton.declarations + '\nendmodule\n',
                    interfaces=context['child_interfaces'],
                    include_dirs=partial_artifacts.get('compiler_include_dirs', ()),
                    headers=partial_artifacts.get('compiler_headers', ()),
                    evidence_dir=Path(self.output_root) / f'generate/metadata/compiler/{module.name}/frame')
                if checked['status'] != 'pass':
                    return [Issue(('declarations',), 'Shared declarations do not compile: ' +
                        '; '.join(checked.get('errors', [])) +
                        '. Use the supplied read-only macro headers; `define names require a backtick.')]
            return skeleton_issues(skeleton, name=module.name,
                requirement_ids=[r.id for r in requirements], interface=interface)
        result = request(self, ModuleBody if interface else Skeleton, context, operation='skeleton', module=module.name,
            validate=validate, repair_context=repair,
            images=sources.image_paths([sid for r in requirements if r.id in module.requirement_refs for sid in r.source_refs]))
        return materialize(result)
