"""Public module boundaries and scoped elaboration through the trusted verifier."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import tempfile

from .common import read_json


def load_context(path: Path) -> dict:
    context = read_json(path)
    if not isinstance(context, dict) or context.get("task_level") != "module":
        raise ValueError("--rtl-task-context must contain a module boundary")
    import re
    names = [context.get("top_module", ""), *context.get("external_modules", [])]
    if any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", n) for n in names):
        raise ValueError("Invalid module name in task context")
    if context["top_module"] in context.get("external_modules", []):
        raise ValueError("Target module cannot also be an external dependency")
    return context


def instruction(context: dict) -> str:
    if not context:
        return ""
    return ("\nMODULE TASK BOUNDARY (authoritative):\n" + json.dumps(context, ensure_ascii=False) +
            "\nGenerate the required top and necessary private helpers only. Fixed external_modules are supplied by "
            "the verification environment; never plan, implement or redefine them. Preserve the target interface exactly. "
            "External instantiations belong to the target's behavior; they are not generated children in the repository hierarchy.\n")


def external_interfaces(context: dict) -> list[dict]:
    from zerorepo.rtl_impl.rtl_kg.structure import parse_modules
    result = []
    for name, declaration in context.get("dependency_interfaces", {}).items():
        module = next((m for m in parse_modules(declaration) if m["name"] == name), None)
        if module:
            ports = [{"name": p, "direction": attrs["dir"], "width": attrs.get("width_expr") or "1"}
                     for p, attrs in module["ports"]]
            result.append({"module": name, "ports": sorted(ports, key=lambda p: p["name"])})
    return result


def syntax_checker(rtl_path: str, top_module=None, include_dirs=None, support_files=None):
    from .realbench import simulate
    descriptor = os.environ.get("ZEROREPO_RTL_MODULE_DESCRIPTOR")
    if not descriptor:
        raise ValueError("Module elaboration requires the experiment verification descriptor")
    desc = read_json(Path(descriptor))
    source = Path(rtl_path).resolve()
    directory = Path(tempfile.mkdtemp(prefix="module-lint-", dir=os.environ.get("TMPDIR")))
    generated = directory / "sources"
    generated.mkdir()
    sources = [source]
    if support_files is None:
        sources += [p for p in source.parent.iterdir() if p.suffix in {".v", ".sv"} and p != source and p.name != "tb.sv"]
    else:
        sources += [Path(p).resolve() for p in support_files]
    for item in [*sources, *source.parent.glob("*.vh"), *source.parent.glob("*.svh")]:
        target = generated / item.name
        if target.exists() and target.read_bytes() != item.read_bytes():
            raise ValueError(f"Ambiguous syntax support filename: {item.name}")
        shutil.copy2(item, target)
    # Canonical macro headers are staged by simulate; identical copies are accepted.
    result = simulate(desc, generated, directory / "check", lint_top=top_module or desc["top_module"])
    output = read_json(directory / "check/compile_output.json", {})
    return result["status"] == "pass", json.dumps({"stdout": output.get("stdout", ""),
        "stderr": output.get("stderr", result.get("message", ""))}, ensure_ascii=False)


@contextmanager
def syntax_context(task):
    from zerorepo.rtl_impl.debug_agent.verification_context import verification_context
    desc_path = os.environ.get("ZEROREPO_RTL_MODULE_DESCRIPTOR")
    if not desc_path:
        raise ValueError("--rtl-task-context requires a trusted module verification descriptor")
    desc = read_json(Path(desc_path))
    context = task.module_task_context
    if context != read_json(Path(desc["snapshot"]) / "task_context.json"):
        raise ValueError("Module task context differs from the frozen input")
    with verification_context(syntax_checker):
        yield
