"""Task discovery and read-only experiment preflight."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

import yaml

from zerorepo.config.paths import realbench_root, verilator_bin

from .common import expand, protect_config, redact
from .verification import inspect_task

BUILTINS = ("zerorepo", "codex", "claude_code")


def discover_tasks(dataset: Path, benchmark: str = "rtl_dataset") -> dict[str, dict]:
    if benchmark == "realbench":
        from .realbench import discover
        return discover(dataset)
    tasks = {}
    if not dataset.is_dir():
        raise ValueError(f"Dataset directory does not exist: {dataset}")
    for directory in sorted(dataset.iterdir()):
        if not directory.is_dir() or not (directory / "verify_test").is_dir():
            continue
        specs = sorted(directory.glob("*.md"))
        verifiers = sorted((directory / "verify_test").glob("*verify.py"))
        if len(specs) != 1 or len(verifiers) != 1:
            raise ValueError(f"Task {directory.name} needs exactly one spec and verifier; found {len(specs)}, {len(verifiers)}")
        tasks[directory.name] = {"name": directory.name, "directory": str(directory.resolve()),
                                 "spec": str(specs[0].resolve()), "verifier": str(verifiers[0].resolve())}
    return tasks


def load_config(path: Path) -> dict:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ValueError(f"Invalid YAML: {path}{location}") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("llm"), dict):
        raise ValueError("Experiment YAML must contain an llm mapping")
    config = expand(raw)
    # Use the pipeline's exact field normalization/defaults and env semantics.
    from zerorepo.rpg_gen.base.llm_client import LLMConfig
    llm = LLMConfig.from_dict(config["llm"])
    llm.model = llm.model.strip()
    if not llm.model:
        raise ValueError("llm.model must be nonempty")
    host = urlsplit(llm.base_url or "").hostname
    fallback = "DEEPSEEK_API_KEY" if host == "api.deepseek.com" else (
        "ANTHROPIC_API_KEY" if llm.resolve_provider() == "anthropic" else "OPENAI_API_KEY")
    llm.api_key = llm.api_key or os.environ.get(fallback)
    config["llm"] = llm.to_dict()
    settings = config.setdefault("experiments", {})
    if not isinstance(settings, dict) or not isinstance(settings.get("agents", {}), dict):
        raise ValueError("experiments and experiments.agents must be mappings")
    if not isinstance(settings.get("tasks", {}), dict):
        raise ValueError("experiments.tasks must be a mapping")
    requested_python = str(settings.get("python", sys.executable))
    found_python = shutil.which(requested_python)
    # absolute() preserves venv interpreter symlinks; resolve() would lose them.
    settings["python"] = str(Path(found_python).absolute()) if found_python else requested_python
    for name, agent in settings.get("agents", {}).items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name) or not isinstance(agent, dict):
            raise ValueError(f"Invalid agent configuration: {name}")
        if "model" in agent:
            raise ValueError(f"Agent {name}: set the shared llm.model, not a per-agent model")
        if "command" in agent and (not isinstance(agent["command"], list) or not agent["command"] or
                                   not all(isinstance(v, str) for v in agent["command"])):
            raise ValueError(f"Agent {name}.command must be a nonempty argv list")
        if "command" in agent and name in BUILTINS:
            raise ValueError(f"Built-in agent {name} uses binary, not command; register a new name for custom commands")
        if not isinstance(agent.get("env", {}), dict) or not all(isinstance(v, str) for v in agent.get("env", {}).values()):
            raise ValueError(f"Agent {name}.env must map names to strings")
    return config


def python_binary(config: dict) -> str:
    return str(config.get("experiments", {}).get("python", sys.executable))


def toolchain_bin(config: dict) -> str:
    configured = config.get("experiments", {}).get("toolchain_bin") or config.get("rtl_debug", {}).get("toolchain_bin")
    return verilator_bin(configured or "")


def agent_options(config: dict, agent: str) -> dict:
    return config.get("experiments", {}).get("agents", {}).get(agent, {})


def binary(config: dict, agent: str) -> str:
    options = agent_options(config, agent)
    default = python_binary(config) if agent == "zerorepo" else "claude" if agent == "claude_code" else agent
    return options.get("binary", default)


def claude_base_url(config: dict) -> str:
    explicit = agent_options(config, "claude_code").get("base_url")
    default = "https://api.anthropic.com" if config["llm"].get("provider") == "anthropic" else "https://api.openai.com/v1"
    base = explicit or config["llm"].get("base_url") or default
    parts = urlsplit(base)
    if not explicit and parts.hostname == "api.deepseek.com":
        base = "https://api.deepseek.com/anthropic"
    elif not explicit and parts.hostname != "api.anthropic.com" and config["llm"].get("provider") != "anthropic":
        raise ValueError("Claude Code needs an Anthropic-compatible endpoint: set experiments.agents.claude_code.base_url (same model)")
    validate_url(base)
    return base.rstrip("/")


def validate_url(base: str) -> None:
    parts = urlsplit(base)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Model endpoint must be an HTTP URL without embedded credentials, query or fragment")


def executable_info(argv: list[str], flags=None) -> dict:
    executable = shutil.which(argv[0])
    if not executable:
        return {"errors": [f"Executable not found: {argv[0]}"], "version": None}
    try:
        process = subprocess.run([executable, *argv[1:], *(flags or ["--version"])],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
        output = process.stdout.strip() or process.stderr.strip()
        if process.returncode:
            return {"errors": [f"Executable probe failed: {argv[0]} (exit {process.returncode})"], "version": None}
        return {"errors": [], "version": output.splitlines()[0] if output else "unknown", "executable": executable}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"errors": [f"Executable probe failed: {argv[0]} ({type(exc).__name__})"], "version": None}


def check_neo4j(config: dict) -> dict:
    """Read-only dependency probe; never initialize or modify a KG partition."""
    kg = config.get("rtl_kg", {}) or {}
    if not kg.get("enabled", False):
        return {"status": "disabled", "errors": [], "warnings": []}
    connection = kg.get("neo4j", {}) or {}
    uri = str(connection.get("uri", "bolt://localhost:7687")).strip()
    user = str(connection.get("user", "neo4j")).strip()
    password = str(connection.get("password", "neo4j123456")).strip()
    result = {"status": "ready", "uri": uri, "errors": [], "warnings": []}
    try:
        from neo4j import GraphDatabase, Query
        from neo4j.exceptions import ServiceUnavailable, SessionExpired
        for attempt in range(3):
            try:
                with GraphDatabase.driver(uri, auth=(user, password), connection_timeout=3,
                                          connection_acquisition_timeout=5, max_transaction_retry_time=0) as driver:
                    driver.verify_connectivity()
                    with driver.session() as session:
                        # A new driver discards defunct pooled connections. This
                        # probe is read-only; never retry auth/query errors.
                        session.run(Query("RETURN 1 AS ok", timeout=30)).single()
                break
            except (ServiceUnavailable, SessionExpired):
                if attempt == 2:
                    raise
                time.sleep(attempt + 1)
    except Exception as exc:
        _, credentials = protect_config(config)
        diagnostic = redact(str(exc), [*credentials.values(), password])[:1000]
        result["status"] = "unavailable"
        message = f"Neo4j preflight failed ({type(exc).__name__}): {diagnostic}"
        if "Auth" in type(exc).__name__:
            message += "; check rtl_kg.neo4j.user/password"
        elif "TransactionTimedOut" in str(getattr(exc, "code", "")):
            message += "; Neo4j accepted the connection but the read-only probe exceeded its 30s transaction timeout; check database startup and resource load"
        else:
            message += "; check that Neo4j is running and rtl_kg.neo4j.uri is reachable"
        result["errors" if str(kg.get("mode", "required")).strip().lower() == "required" else "warnings"].append(message)
    return result


def preflight(config: dict, tasks: dict, agents: list[str]) -> dict:
    shared = []
    settings = dict(config.get("experiments", {}))
    settings.setdefault("reference_root", config.get("rtl_debug", {}).get("oracle_root") or str(realbench_root()))
    if not config["llm"].get("api_key"):
        shared.append("Missing llm.api_key (or its provider environment variable)")
    if config["llm"].get("base_url"):
        validate_url(config["llm"]["base_url"])
    python = executable_info([python_binary(config)])
    shared.extend(python["errors"])
    toolbin = toolchain_bin(config)
    tool = executable_info([str(Path(toolbin) / "verilator") if toolbin else "verilator"])
    shared.extend(tool["errors"])
    task_results = {}
    for name, task in tasks.items():
        try:
            task_results[name] = inspect_task(task, settings)
        except Exception as exc:
            task_results[name] = {"errors": [f"Verifier preflight failed: {type(exc).__name__}: {exc}"]}
    results = {}
    for agent in agents:
        options = agent_options(config, agent)
        if agent not in BUILTINS and not options.get("command"):
            raise ValueError(f"Unknown agent {agent}; configure experiments.agents.{agent}.command")
        argv = [options["command"][0]] if options.get("command") else [binary(config, agent)]
        if argv[0] == "{python}":
            argv[0] = python_binary(config)
        info = executable_info(argv, options.get("version_args"))
        info["errors"] = [*shared, *info["errors"]]
        try:
            if agent == "codex":
                from zerorepo.rtl_impl.codex_debug.provider import provider_config
                from zerorepo.rtl_impl.debug_agent.config import OpenAIConfig
                provider_config(OpenAIConfig(model=config["llm"]["model"], base_url=config["llm"].get("base_url"),
                                             reasoning_effort=config["llm"].get("extra", {}).get("reasoning_effort")))
                if not info["errors"]:
                    help_text = subprocess.run([info["executable"], "exec", "--help"], capture_output=True, text=True, timeout=15).stdout
                    if "--ignore-user-config" not in help_text:
                        info["errors"].append("Codex CLI must support exec --ignore-user-config; update Codex")
            elif agent == "claude_code":
                claude_base_url(config)
                if not info["errors"]:
                    help_text = subprocess.run([info["executable"], "--help"], capture_output=True, text=True, timeout=15).stdout
                    if "--bare" not in help_text:
                        info["errors"].append("Claude Code must support --bare; update Claude Code")
            elif agent == "zerorepo":
                info["dependencies"] = {"neo4j": check_neo4j(config)}
                info["errors"].extend(info["dependencies"]["neo4j"]["errors"])
                info["warnings"] = info["dependencies"]["neo4j"]["warnings"]
                debug = config.get("rtl_debug", {})
                if debug.get("enabled", True) and debug.get("backend", "repo_react") == "codex":
                    dependency = executable_info([debug.get("codex_bin", "codex")])
                    info["errors"].extend("ZeroRepo Codex debug: " + e for e in dependency["errors"])
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            info["errors"].append(f"Agent configuration: {exc}")
        results[agent] = info
    return {"agents": results, "tasks": task_results, "toolchain_bin": toolbin, "verilator": tool.get("version")}
