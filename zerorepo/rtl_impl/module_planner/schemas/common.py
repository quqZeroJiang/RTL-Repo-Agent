from typing import Any, Dict, List, Literal
from pydantic import BaseModel, Field, model_validator

class PlannerTaskInput(BaseModel):
    task_id: str = Field(..., min_length=1)
    spec_md_files: List[str] = Field(..., min_length=1)
    spec_images: List[str] = Field(default_factory=list)
    project_type: str = Field(default="light_repo_spec2rtl")
    notes: str = Field(default="")
    required_top_module: str = Field(default="", pattern=r"^(?:[A-Za-z_][A-Za-z0-9_$]*)?$")
    top_spec_file: str = Field(default="")
    module_task_context: Dict[str, Any] = Field(default_factory=dict)
    rtl_flow: Literal["repo", "module"] = "repo"

    @model_validator(mode="after")
    def validate_inputs(self) -> "PlannerTaskInput":
        self.spec_md_files = [item.strip() for item in self.spec_md_files if str(item).strip()]
        self.spec_images = [item.strip() for item in self.spec_images if str(item).strip()]
        if not self.spec_md_files:
            raise ValueError("spec_md_files must contain at least one Markdown file path.")
        return self
