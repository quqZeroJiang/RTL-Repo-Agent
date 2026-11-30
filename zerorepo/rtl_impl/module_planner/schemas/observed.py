"""Observed RTL facts, with no generated behavior-contract schema."""
from typing import Literal
from pydantic import BaseModel, Field

class ContractModel(BaseModel):
    pass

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
    syntax_check: dict = Field(default_factory=dict)
    structural_status: Literal['checked', 'unavailable'] = 'unavailable'
