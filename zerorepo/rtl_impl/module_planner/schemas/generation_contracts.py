"""Code-independent expectations and independently observed implementation evidence."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .planning import TaskPlanningContract


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GenerationContractConfig(ContractModel):
    refinement_retry_epoch: int = Field(default=0, ge=0)
    fragment_repair_attempts: int = Field(default=2, ge=0, le=10)
    merge_repair_attempts: int = Field(default=2, ge=0, le=10)
    simulation_vectors: int = Field(default=128, ge=1, le=4096)
    simulation_cycles: int = Field(default=32, ge=1, le=4096)
    simulation_seed: int = 0
    simulation_timeout_seconds: float = Field(default=120, gt=0)

    def behavior_options(self):
        return {"vectors": self.simulation_vectors, "cycles": self.simulation_cycles,
                "seed": self.simulation_seed, "timeout": self.simulation_timeout_seconds}


class PackedLayout(ContractModel):
    rows: int = Field(gt=0, le=256)
    columns: int = Field(gt=0, le=256)
    element_bits: int = Field(gt=0, le=256)
    order: Literal["row_major", "column_major"]
    first_element: Literal["msb", "lsb"]
    source_refs: list[str] = Field(default_factory=list)
    evidence: list[dict[str, str]] = Field(default_factory=list)


class ElementPermutation(ContractModel):
    """Layout-aware wiring, independent of a candidate's RTL expression."""
    source: str
    axis: Literal["rows", "columns"]
    offsets: list[int]


class ChildPortConnection(ContractModel):
    module: str
    port: str
    task_id: str
    signal: str
    instance: str = ""


class SymbolBinding(ContractModel):
    name: str
    width: str = "1"
    meaning: str = ""
    state_id: str = ""
    logical_value: str = ""
    declaration_owner: str = ""
    driver_owner: str = ""
    consumers: list[str] = Field(default_factory=list)
    direction: Literal["input", "output", "inout", "internal"] = "internal"
    origin: Literal["specification", "implementation_decision"] = "implementation_decision"
    source_refs: list[str] = Field(default_factory=list)
    layout: PackedLayout | None = None


class BehaviorRelation(ContractModel):
    """Restricted SV expressions, compiled into a testbench, never Python eval."""
    id: str
    obligation_id: str
    kind: Literal["combinational", "state_update", "invariant"]
    target: str = ""
    expression: str
    guard: str = "1'b1"
    # Applicability is not an update enable: false makes no assertion about
    # this obligation. guard=false still asserts hold when applicable.
    applies_when: str = "1'b1"
    permutation: ElementPermutation | None = None
    clock: str = ""
    edge: Literal["posedge", "negedge"] = "posedge"
    reset: str = ""
    reset_active: Literal[0, 1] = 0
    reset_kind: Literal["none", "synchronous", "asynchronous"] = "none"
    reset_value: str = ""
    assumptions: list[str] = Field(default_factory=list)
    source_refs: list[str] = Field(default_factory=list)


class ContractAssumption(ContractModel):
    id: str
    description: str
    expression: str = ""
    provider_task_id: str = ""
    provider_relation_id: str = ""
    external: bool = False
    source_refs: list[str] = Field(default_factory=list)


class ExpectedFragmentContract(ContractModel):
    task_id: str
    obligation_ids: list[str] = Field(default_factory=list)
    supporting_obligation_ids: list[str] = Field(default_factory=list)
    planning: TaskPlanningContract = Field(default_factory=TaskPlanningContract)
    may_declare: list[str] = Field(default_factory=list)
    may_write: list[str] = Field(default_factory=list)
    assumptions: list[ContractAssumption] = Field(default_factory=list)
    relations: list[BehaviorRelation] = Field(default_factory=list)
    binding_complete: bool = False
    process_kind: Literal["unknown", "combinational", "sequential", "declarations", "helper", "instance"] = "unknown"


class RefinementIssue(ContractModel):
    code: str
    path: str
    message: str
    actual: object = None
    allowed: object = None
    source_refs: list[str] = Field(default_factory=list)


class RefinementWorkState(ContractModel):
    schema_version: str = "contract_refinement_work_v1"
    input_fingerprint: str
    source_fingerprint: str = ""
    retry_epoch: int = 0
    attempts: int = 0
    total_attempts: int = 0
    no_progress: int = 0
    accepted: dict = Field(default_factory=dict)
    pending: dict = Field(default_factory=dict)
    issues: list[RefinementIssue] = Field(default_factory=list)
    events: list[dict] = Field(default_factory=list)
    inflight: bool = False
    finished: bool = False


class ModuleContractBundle(ContractModel):
    schema_version: str = "module_generation_contract_v1"
    module: str
    source_fingerprint: str
    contract_fingerprint: str = ""
    refinement_status: Literal["complete", "partial"] = "partial"
    symbols: list[SymbolBinding] = Field(default_factory=list)
    tasks: list[ExpectedFragmentContract] = Field(default_factory=list)
    diagnostics: list[str] = Field(default_factory=list)
    child_interfaces: list[dict] = Field(default_factory=list)
    connections: list[ChildPortConnection] = Field(default_factory=list)
    binding_revision: int = 0
    # Derived from accepted Expected expressions, never from candidate RTL.
    expected_read_bindings: list[dict] = Field(default_factory=list)


class ObservedAssignment(ContractModel):
    targets: list[str]
    reads: list[str] = Field(default_factory=list)
    control_reads: list[str] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)
    expression: str = ""
    operator: str = "="
    process_id: str
    scope: str = "module"
    clock_events: list[str] = Field(default_factory=list)
    line: int


class ObservedFragmentContract(ContractModel):
    schema_version: str = "observed_fragment_contract_v1"
    code_fingerprint: str
    analysis_mode: Literal["ast", "unavailable"] = "unavailable"
    complete: bool = False
    declarations: dict[str, str] = Field(default_factory=dict)
    declaration_sites: dict[str, list[int]] = Field(default_factory=dict)
    functions: dict[str, list[int]] = Field(default_factory=dict)
    local_symbols: list[str] = Field(default_factory=list)
    ports: list[dict[str, str]] = Field(default_factory=list)
    assignments: list[ObservedAssignment] = Field(default_factory=list)
    instances: list[dict] = Field(default_factory=list)
    processes: list[dict] = Field(default_factory=list)
    reads: list[str] = Field(default_factory=list)
    writes: list[str] = Field(default_factory=list)
    potential_writes: list[str] = Field(default_factory=list)
    diagnostics: list[str] = Field(default_factory=list)


class ContractCheckItem(ContractModel):
    id: str
    status: Literal["pass", "fail", "unknown", "skipped"]
    method: Literal["static", "simulation", "coverage", "composition"]
    message: str
    task_id: str = ""
    obligation_id: str = ""
    line: int | None = None
    expected: str = ""
    actual: str = ""
    source_refs: list[str] = Field(default_factory=list)


class ContractCheckReport(ContractModel):
    schema_version: str = "contract_check_v1"
    module: str
    phase: str
    code_fingerprint: str
    contract_fingerprint: str
    checker_version: str
    check_input_fingerprint: str = ""
    items: list[ContractCheckItem] = Field(default_factory=list)
    tool_errors: list[str] = Field(default_factory=list)
    artifacts: list[str] = Field(default_factory=list)
    repair_attempts: int = 0

    @property
    def failures(self):
        return [item for item in self.items if item.status == "fail"]


class CompositionAction(ContractModel):
    task_id: str
    action: Literal["retain", "move", "rename", "rewrite", "complete_missing"]
    reason: str
    obligation_ids: list[str] = Field(default_factory=list)


class CompositionPlan(ContractModel):
    schema_version: str = "fragment_composition_v1"
    module: str
    contract_fingerprint: str
    fragments_fingerprint: str
    actions: list[CompositionAction] = Field(default_factory=list)
    relations: list[dict] = Field(default_factory=list)
    issues: list[ContractCheckItem] = Field(default_factory=list)
    missing_tasks: list[str] = Field(default_factory=list)
    renames: dict[str, str] = Field(default_factory=dict)
    agent_planned: bool = False
    diagnostics: list[str] = Field(default_factory=list)


class CompositionActionPatch(ContractModel):
    task_id: str
    action: Literal["retain", "move", "rename", "rewrite", "complete_missing"]
    reason: str


class CompositionDecisionPatch(ContractModel):
    actions: list[CompositionActionPatch] = Field(default_factory=list)
    renames: dict[str, str] = Field(default_factory=dict)
