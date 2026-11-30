"""Design decisions only. Runtime identities and checkpoints live outside these DTOs."""
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field

from zerorepo.rtl_impl.planning_version import PLANNING_VERSION
Name = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_$]*$")]


class Decision(BaseModel):
    # Harmless commentary/legacy metadata is discarded, never a reason to
    # regenerate a design. Required design fields are still validated.
    model_config = ConfigDict(extra="ignore")


class RequirementDraft(Decision):
    text: str = Field(min_length=1)
    source_refs: list[str] = Field(min_length=1)


class Requirements(Decision):
    requirements: list[RequirementDraft]


class Specification(Requirements):
    top_module: Name | None = None


class TopName(Decision):
    top_module: Name


class Requirement(Decision):
    id: str
    text: str
    source_refs: list[str]


class Module(Decision):
    name: Name
    goal: str
    requirement_refs: list[str]
    children: list[Name] = Field(default_factory=list)
    connections: list[str] = Field(default_factory=list)


class Architecture(Decision):
    modules: list[Module] = Field(min_length=1)


class Candidates(Decision):
    candidates: list[Architecture] = Field(min_length=3, max_length=3)


class Ranking(Decision):
    order: list[str] = Field(min_length=3, max_length=3)
    reason: str


class Selection(Decision):
    candidate: str
    reason: str


class Responsibility(Decision):
    goal: str
    requirement_refs: list[str]


class Responsibilities(Decision):
    responsibilities: list[Responsibility] = Field(min_length=1)


class Block(Decision):
    id: Name
    kind: Literal["combinational", "sequential", "instance", "function", "constant"]
    goal: str
    reads: list[Name] = Field(default_factory=list)
    writes: list[Name] = Field(default_factory=list)
    depends_on: list[Name] = Field(default_factory=list)
    requirement_refs: list[str] = Field(default_factory=list)
    clock_events: list[str] = Field(default_factory=list)


class ModuleBody(Decision):
    declarations: str = ""
    blocks: list[Block] = Field(min_length=1)


class Skeleton(ModuleBody):
    header: str = Field(min_length=1)


class Code(Decision):
    code: str = Field(min_length=1)


class TaskIndex(Decision):
    module: Name
    block_ids: list[Name]


class ModuleResult(BaseModel):
    module: str
    status: str = "completed"
    error: str = ""
    fragment_file: str = ""
    merged_file: str = ""


class PipelineResult(BaseModel):
    schema_version: str = PLANNING_VERSION
    task_id: str
    module_order: list[str]
    module_files: list[ModuleResult] = Field(default_factory=list)
    debug_files: list = Field(default_factory=list)
    system_debug: object = None
    latest_system_debug: object = None
    status: str = "completed"
    rtl_fingerprints: dict[str, str] = Field(default_factory=dict)
