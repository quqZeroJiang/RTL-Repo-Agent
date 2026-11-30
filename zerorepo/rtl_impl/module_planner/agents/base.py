"""Common stage capabilities: configured client, tools, observer and request budgets."""
from pydantic import BaseModel
from zerorepo.rpg_gen.base.llm_client import Memory
from ..interfaces import NullPlanningArtifactSink, NullPlanningContextProvider
from ..utils.planner_logger import get_planner_logger


class StageGenerationError(ValueError):
    pass


def model_dump(value):
    return value.model_dump(mode='json') if isinstance(value, BaseModel) else value


def validate_model(cls, value):
    return cls.model_validate(value)


class BaseStageAgent:
    stage_name = ''
    system_role = ''

    def __init__(self, llm_client, context_provider=None, artifact_sink=None, logger=None):
        self.llm_client = llm_client
        self.output_root = getattr(llm_client, "output_root", None)
        self.context_provider = context_provider or NullPlanningContextProvider()
        self.artifact_sink = artifact_sink or NullPlanningArtifactSink()
        self.logger = logger or get_planner_logger('rtl_module_planner.' + self.stage_name)

    def _create_stage_memory(self):
        return Memory(context_window=4)

    def _complete_public(self, *, memory, images=None, module='', attempt=1, **kwargs):
        kwargs.setdefault('request_options', self.llm_client.request_options(
            stage=self.stage_name, module=module, output_root=self.output_root, attempt=attempt))
        return self.llm_client.complete_with_memory(memory=memory, images=images, **kwargs)
