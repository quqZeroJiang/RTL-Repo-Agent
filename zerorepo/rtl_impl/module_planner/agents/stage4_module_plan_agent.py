"""Stage4 is deterministic for both repository and module tasks."""
from .base import BaseStageAgent
from ..schemas.compact import TaskIndex
from ..utils.compact_planning import order_graph


class Stage4ModulePlanAgent(BaseStageAgent):
    stage_name = 'stage4_module_plans'

    def run_module(self, module, skeleton):
        return TaskIndex(module=module, block_ids=order_graph({b.id: b.depends_on for b in skeleton.blocks}))
