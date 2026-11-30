"""Shared runtime boundary; importing it never loads planner/model code."""
PLANNING_VERSION = 'planning_compact_v1'


class PlanningEnvironmentError(RuntimeError):
    """Recoverable infrastructure interruption, not an agent functional failure."""


def require_case_version(root):
    from pathlib import Path
    import json
    root = Path(root)
    marker = root / 'plan/state/planning_version.json'
    if marker.is_file():
        if json.loads(marker.read_text()).get('version') == PLANNING_VERSION:return
    else:
        # main.py initializes KG before PlannerRunner.run(). This connection
        # state is infrastructure metadata, not evidence of a legacy plan.
        bootstrap = root / 'plan/state/kg/rtl_kg_state.json'
        if not any(path != bootstrap for path in (root / 'plan').rglob('*.json')):
            return
    raise ValueError('Legacy planning case is read-only with planning_compact_v1; use the frozen runtime or a new output directory')


def require_batch_version(manifest):
    if any(r['agent'] == 'zerorepo' for r in manifest.get('runs', [])) and manifest.get('planning_version') != PLANNING_VERSION:
        raise ValueError('Legacy ZeroRepo batch is read-only with the new planner. Continue with '
                         '.legacy_runtimes/pre_compact_*/resume.sh --batch <original-batch>; '
                         'start a new batch for planning_compact_v1. No automatic conversion or sample regeneration.')
