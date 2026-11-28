"""Stage1: concise requirements, originals held once by SourceIndex."""
from .base import BaseStageAgent
from pathlib import Path
from ..schemas.compact import Requirements, Requirement, Specification, TopName
from ..utils.compact_planning import request, Issue, boundary_summary


class Stage1Agent(BaseStageAgent):
    stage_name = 'stage1_contracts'
    system_role = ('Understand the RTL specification. Extract concise implementation requirements: algorithm, '
                   'priority, reset/hold behavior and latency. Preserve numeric details and tables by source reference; '
                   'do not restate ports, metadata, evidence quotes or invent formal obligations. Images are specifications too. '
                   'For repository specifications, identify top_module only when explicitly stated; otherwise return null. '
                   'Keep each requirement short; leave lookup tables and detailed algorithms in the readable original.')

    def run(self, task_input, partial_artifacts):
        sources = partial_artifacts['sources']
        requirements = []
        self.detected_top = None
        reported_tops = set()
        groups, current, size = [], [], 0
        for sid, text in sources.read(sources.sections).items():
            if current and size + len(text) > 16000:
                groups.append(current)
                current, size = [], 0
            current.append(sid)
            size += len(text)
        if current:groups.append(current)
        for index, refs in enumerate(groups):
            if index == 0:refs = refs + [i['id'] for i in sources.manifest['images']]
            result = request(self, Requirements if task_input.required_top_module else Specification,
                {'original': sources.read(refs), 'fixed_boundary': boundary_summary(partial_artifacts['boundary'])
                    if task_input.rtl_flow == 'module' else partial_artifacts['boundary']},
                operation=f'requirements_{index+1}', images=task_input.spec_images if index == 0 else None,
                validate=lambda p: [Issue(('requirements', i), 'Use source IDs from the supplied original sections')
                    for i, r in enumerate(p.requirements) if set(r.source_refs) - set(refs)])
            offset = len(requirements)
            if getattr(result, 'top_module', None):reported_tops.add(result.top_module)
            requirements.extend(Requirement(id=f'R{offset+i+1}', text=r.text, source_refs=r.source_refs)
                                for i, r in enumerate(result.requirements))
        if not task_input.required_top_module:
            if len(reported_tops) == 1:self.detected_top = next(iter(reported_tops))
            else:
                # Resolve a hardware name, never substitute the runtime task ID
                # as an authoritative RTL interface name.
                role = self.system_role
                self.system_role = ('Identify the canonical RTL top module from the specification. Preserve its spelling. '
                                    'Read original sources when necessary. Return only the required top_module name.')
                try:
                    result = request(self, TopName, {'requirements': [r.model_dump() for r in requirements],
                        'spec_names': [Path(p).name for p in task_input.spec_md_files],
                        'reported_names': sorted(reported_tops)}, operation='resolve_top')
                finally:self.system_role = role
                self.detected_top = result.top_module
        return requirements
