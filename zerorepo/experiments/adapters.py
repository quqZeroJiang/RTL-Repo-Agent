"""Native CLI adapters. Credentials are supplied only through child environments."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil

import yaml

from .common import ROOT, SCRIPT, digest, protect_config
from .config import agent_options, binary, claude_base_url, python_binary
from .verification import write_launcher


def prompt_for(state: dict) -> str:
    attempt = Path(state["directory"])
    input_dir = attempt / "input"
    workspace = attempt / "workspace"
    spec = input_dir / "rtl_dataset" / state["task"] / state["spec_name"]
    command = shlex.join([state["python"], str(input_dir / "verify.py"), str(workspace / "rtl")])
    return f"""阅读 `{spec}`，根据 Spec 从零完成这个系统级、多模块 RTL 任务。直接执行任务，不要进入 Plan 模式等待确认。

允许读取的任务资料仅限 `{input_dir}` 和你本次的工作目录 `{workspace}`，以及验证入口提供的本次日志、结果和波形。禁止读取其他目录的代码、历史实验结果、其他 Agent 的输出或官方 Golden RTL；不得搜索互联网或使用已有实现。允许执行提供的验证入口和系统工具链，但不得查阅验证构建目录中的参考实现或由其生成的 C++ 代码。

先分析 Spec，记录顶层和子模块划分、接口、数据流、控制逻辑和关键位宽，再开始编码。按功能拆分为多个 `.v` 文件，必须使用 Verilog，不使用 SystemVerilog 专属语法。所有交付 RTL 和头文件写入 `{workspace / 'rtl'}`；不要将 testbench 或参考实现放入交付目录。输入和验证入口不得修改。

实现后执行以下系统顶层验证命令（已配置工具链，无需 conda activate）：
{command}
使用这个入口，避免直接运行原脚本导致相对资源路径失效。验证入口负责执行原始任务脚本，输出日志和波形路径。若失败，最多进行 30 轮修复。每轮根据编译日志、Testbench mismatch、首次失败周期及其前后波形定位根因，再修改和验证，避免盲目 patch。

波形和测试反馈只能用于定位实现错误，禁止针对固定输入、固定 cycle、固定随机种子或公开测试轨迹硬编码。所有修复都应能由 Spec 的功能语义解释。目标是完成模块化 Verilog 并通过系统级验证。

持续将规划、生成、每轮修复依据、验证命令和结果写入 `{attempt / 'process.md'}`；最终简要汇报模块划分、生成文件、修复轮数及验证结果。没有验证证据时不得声称通过。
"""


def clean_environment() -> dict[str, str]:
    # Prevent ambient model/debug overrides and auto-discovered CLI integrations
    # from changing the shared YAML experiment. Preserve the worker's secrets.
    prefixes = ("OPENAI_", "ANTHROPIC_", "CLAUDE_", "CLAUDECODE", "CODEX_", "ZEROREPO_", "DEEPSEEK_")
    return {key: value for key, value in os.environ.items() if not key.startswith(prefixes)}


def prepare(state: dict, config: dict, *, dry_run: bool = False) -> dict:
    attempt = Path(state["directory"])
    runtime, workspace, inputs = (attempt / name for name in ("runtime", "workspace", "input"))
    llm = config["llm"]
    agent = state["agent"]
    options = agent_options(config, agent)
    python = python_binary(config)
    env = clean_environment()
    env.update({"PYTHONUNBUFFERED": "1", "PYTHONPATH": str(ROOT),
                "TMPDIR": str(runtime / "tmp"), "XDG_CACHE_HOME": str(runtime / "cache"),
                "ZEROREPO_RTL_KG_PARTITION": "experiment_" + digest([state["batch_id"], state["run_id"], state["attempt"]])[:32]})
    if not dry_run:
        (runtime / "tmp").mkdir(exist_ok=True)
    env["PATH"] = state.get("toolchain_bin", "") + os.pathsep + os.environ.get("PATH", "")
    frozen, credentials = protect_config(config)
    env.update(credentials)
    # Standard names are available to custom adapters, never expanded in argv.
    env.update({"RTL_EXPERIMENT_MODEL": llm["model"], "RTL_EXPERIMENT_API_KEY": llm.get("api_key") or "",
                "RTL_EXPERIMENT_BASE_URL": llm.get("base_url") or ""})
    history = attempt / "verification/history"
    descriptor = Path(state["task_descriptor"])
    if not dry_run:
        write_launcher(inputs / "verify.py", descriptor, python, SCRIPT, history)
    prompt = prompt_for(state)
    if not dry_run:
        (attempt / "prompt.txt").write_text(prompt, encoding="utf-8")
    ignored = []
    command = []
    stdin = None
    if agent == "zerorepo":
        proxy = runtime / "oracle/system_task" / state["task"] / "verify_test"
        if not dry_run:
            shutil.copytree(inputs / "rtl_dataset" / state["task"] / "verify_test", proxy)
            write_launcher(proxy / state["verifier_name"], descriptor, python, SCRIPT, history)
        frozen.setdefault("rtl_debug", {}).update({"oracle_root": str(runtime / "oracle"),
            "toolchain_bin": state.get("toolchain_bin", ""), "codex_use_llm_config": True,
            "codex_model": "", "codex_profile": ""})
        env.update({"ZEROREPO_CODEX_USE_LLM_CONFIG": "true", "ZEROREPO_CODEX_MODEL": "",
                    "ZEROREPO_CODEX_PROFILE": "", "CODEX_HOME": str(runtime / "codex_home")})
        command = [python, str(ROOT / "main.py"), "--config", str(runtime / "config.yaml"),
                   "--phase", "rtl_planner", "--rtl-spec", str(inputs / "rtl_dataset" / state["task"] / state["spec_name"]),
                   "--repo", str(workspace), "--checkpoint", str(workspace / "plan/state/kg"),
                   "--rtl-output-dir", str(workspace)]
    elif agent == "codex":
        from zerorepo.rtl_impl.codex_debug.provider import API_KEY_ENV, model_catalog, provider_config
        from zerorepo.rtl_impl.codex_debug.runner import CodexDebugRunner
        from zerorepo.rtl_impl.debug_agent.config import OpenAIConfig
        shared = OpenAIConfig(model=llm["model"], api_key=llm.get("api_key"), base_url=llm.get("base_url"),
                              reasoning_effort=llm.get("extra", {}).get("reasoning_effort"))
        settings = provider_config(shared)
        # An entirely new home has no auth/session/MCP/skills/plugin history.
        home = runtime / "codex_home"
        if not dry_run:
            home.mkdir(mode=0o700)
        settings.update({"approval_policy": "never", "sandbox_mode": "workspace-write",
                         "project_doc_max_bytes": 0,
                         "features": {"multi_agent": False, "plugins": False, "apps": False}})
        skill_roots = {parent / ".agents/skills" for parent in (workspace, *workspace.parents)}
        skill_roots.update({Path.home() / ".agents/skills", Path("/etc/codex/skills")})
        settings["skills"] = {"bundled": {"enabled": False}, "config": [
            {"path": str(path.resolve()), "enabled": False}
            for path in sorted({p for root in skill_roots for p in root.rglob("SKILL.md")})]}
        catalog = model_catalog(settings)
        if catalog:
            if not dry_run:
                (home / "models.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
            settings["model_catalog_json"] = str(home / "models.json")
        # --ignore-user-config still reads -c overrides, so provide the full
        # managed config explicitly instead of allowing a user's global file.
        if not dry_run:
            (home / "config.toml").write_text(CodexDebugRunner._serialize_toml(settings), encoding="utf-8")
        env.update({"CODEX_HOME": str(home), API_KEY_ENV: llm.get("api_key") or ""})
        command = [state.get("agent_binary") or binary(config, agent), "exec", "--json", "--ignore-user-config", "--ignore-rules",
                   "--skip-git-repo-check", "--sandbox", "workspace-write", "--cd", str(workspace),
                   "--add-dir", str(attempt), "--output-last-message", str(attempt / "logs/final_message.txt")]
        def flatten(data, prefix=""):
            for name, item in data.items():
                key = prefix + "." + name if prefix else name
                if isinstance(item, dict):
                    yield from flatten(item, key)
                else:
                    value = CodexDebugRunner._serialize_toml({"value": item}).split(" = ", 1)[1].strip()
                    yield key + "=" + value
        for assignment in flatten(settings):
            command.extend(["-c", assignment])
        command.append("-")
        stdin = prompt
        ignored = ["temperature", "top_p", "max_tokens", "stop", "stream", "stream_include_usage"]
    elif agent == "claude_code":
        home = runtime / "claude_home"
        if not dry_run:
            home.mkdir(mode=0o700)
        env.update({"CLAUDE_CONFIG_DIR": str(home), "ANTHROPIC_BASE_URL": claude_base_url(config),
                    "ANTHROPIC_API_KEY": llm.get("api_key") or "", "ANTHROPIC_AUTH_TOKEN": llm.get("api_key") or "",
                    "ANTHROPIC_MODEL": llm["model"], "CLAUDE_CODE_SUBAGENT_MODEL": llm["model"],
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(llm["max_tokens"])})
        for alias in ("OPUS", "SONNET", "HAIKU"):
            env["ANTHROPIC_DEFAULT_" + alias + "_MODEL"] = llm["model"]
        if llm.get("extra", {}).get("reasoning_effort"):
            env["CLAUDE_CODE_EFFORT_LEVEL"] = llm["extra"]["reasoning_effort"]
        command = [state.get("agent_binary") or binary(config, agent), "--bare", "-p", "--model", llm["model"],
                   "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                   "--permission-mode", "acceptEdits", "--add-dir", str(attempt),
                   "--allowedTools", "Read", "Edit", "Write", "Bash", "Glob", "Grep"]
        stdin = prompt
        ignored = ["temperature", "top_p", "stop", "stream", "stream_include_usage"]
    else:
        values = {"python": python, "model": llm["model"], "base_url": llm.get("base_url") or "",
                  "workspace": str(workspace), "rtl_dir": str(workspace / "rtl"),
                  "input_dir": str(inputs), "spec": str(inputs / "rtl_dataset" / state["task"] / state["spec_name"]),
                  "prompt_file": str(attempt / "prompt.txt"), "process_file": str(attempt / "process.md"),
                  "verify_script": str(inputs / "verify.py")}
        command = [item.format_map(values) for item in options["command"]]
        if state.get("agent_binary"):
            command[0] = state["agent_binary"]
        env_values = {**values, "api_key": llm.get("api_key") or ""}
        env.update({key: str(value).format_map(env_values) for key, value in options.get("env", {}).items()})
        stdin = prompt if options.get("prompt_stdin", True) else None
        ignored = ["temperature", "top_p", "max_tokens", "stop", "stream", "stream_include_usage", "extra"]
    if not dry_run:
        (runtime / "config.yaml").write_text(yaml.safe_dump(frozen, allow_unicode=True), encoding="utf-8")
    # Catch literal credentials accidentally put in a custom command or URL.
    if any(secret and (arg == secret or len(secret) >= 8 and secret in arg) for secret in credentials.values() for arg in command):
        raise ValueError("Credentials must be supplied through env, never command arguments")
    unmapped = {key: llm[key] for key in ignored if llm.get(key) is not None}
    if agent in {"codex", "claude_code"}:
        other_extra = {key: value for key, value in llm.get("extra", {}).items() if key != "reasoning_effort"}
        if other_extra:
            unmapped["extra"] = other_extra
    return {"command": command, "env": env, "stdin": stdin,
            "unmapped_parameters": protect_config(unmapped)[0]}
