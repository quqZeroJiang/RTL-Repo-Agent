"""Stage2: architecture comparison, or internal responsibilities for a fixed module."""
from pathlib import Path
from .base import BaseStageAgent
from ..schemas.compact import Architecture, Candidates, Ranking, Selection, Responsibilities, Module
from ..utils.compact_planning import request, dump, Issue, architecture_issues, boundary_summary


class Stage2Agent(BaseStageAgent):
    stage_name = 'stage2_repo_skeleton'
    system_role = ('Plan RTL design responsibilities. Keep interfaces and fixed dependencies authoritative. '
                   'Architecture alternatives describe meaningful design choices concisely. Never copy source text or contracts.')

    def run(self, task_input, partial_artifacts):
        requirements = partial_artifacts['requirements']
        top = partial_artifacts['top']
        boundary = partial_artifacts['boundary']
        shared = {'requirements': [dump(r) for r in requirements], 'top': top, 'fixed_boundary': boundary_summary(boundary)}
        if task_input.rtl_flow == 'module':
            plan = request(self, Responsibilities, shared, operation='internal_responsibilities',
                validate=lambda p: [Issue(('responsibilities', i), 'Unknown requirement reference')
                    for i, r in enumerate(p.responsibilities)
                    if set(r.requirement_refs) - {q.id for q in requirements}])
            architecture = Architecture(modules=[Module(name=top, goal='Implement the fixed target module',
                requirement_refs=[r.id for r in requirements])])
            return {'selected': architecture, 'responsibilities': dump(plan)}
        def check(candidates):
            result = []
            for i, candidate in enumerate(candidates.candidates):
                for issue in architecture_issues(candidate, top=top, requirements=requirements,
                    forbidden=[*boundary.get('external_modules', []),
                               *(Path(n).stem for n in boundary.get('fixed_headers', []))]):
                    result.append(Issue(('candidates', i, *issue.path), issue.message))
            return result
        def repair(candidate, scope):
            modules, refs, related = [], [], []
            for path in scope:
                if len(path) != 4 or path[0] != 'candidates' or path[2] != 'modules':return shared
                items = candidate['candidates'][path[1]]['modules']
                current = items[path[3]]
                modules.extend(m['name'] for m in items)
                refs.extend(current.get('requirement_refs', []))
                related.extend(m for m in items if m['name'] in current.get('children', [])
                               or current['name'] in m.get('children', []))
            return {**partial_artifacts['sources'].relevant(requirements, refs), 'top': top,
                    'fixed_boundary': boundary_summary(boundary), 'related_modules': related,
                    'valid_module_names': list(dict.fromkeys(modules)),
                    'valid_requirement_ids': [r.id for r in requirements]}
        candidates = request(self, Candidates, shared, operation='three_candidates', validate=check, repair_context=repair)
        by_id = {f'C{i}': dump(c) for i, c in enumerate(candidates.candidates, 1)}
        def ranking_issues(ranking):
            return [] if set(ranking.order) == set(by_id) else [Issue(('order',), 'Rank each of C1,C2,C3 exactly once')]
        rounds = []
        for i, order in enumerate([list(by_id), list(reversed(by_id))], 1):
            rounds.append(request(self, Ranking,
                {**shared, 'candidates': {key: by_id[key] for key in order},
                 'criteria': 'Correct requirement allocation, simple hierarchy, minimal integration risk. Brief reason.'},
                operation=f'rank_{i}', validate=ranking_issues))
        if rounds[0].order[0] == rounds[1].order[0]:
            selection = Selection(candidate=rounds[0].order[0], reason=rounds[0].reason)
        else:
            selection = request(self, Selection,
                {**shared, 'candidates': by_id, 'rankings': [dump(r) for r in rounds]}, operation='arbitrate',
                validate=lambda s: [] if s.candidate in by_id else [Issue(('candidate',), 'Unknown candidate ID')])
        return {'selected': Architecture.model_validate(by_id[selection.candidate]),
                'candidates': by_id, 'rankings': [dump(r) for r in rounds], 'selection': dump(selection)}
