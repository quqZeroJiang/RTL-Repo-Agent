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
from .repair_budget import MODULE_REPAIR_LIMIT


def prompt_for(state: dict) -> str:
    attempt = Path(state["directory"])
    input_dir = attempt / "input"
    workspace = attempt / "workspace"
    spec = input_dir / "rtl_dataset" / state["task"] / state["spec_name"]
    command = shlex.join([state["python"], str(input_dir / "verify.py"), str(workspace / "rtl")])
    if state.get("task_level") == "module":
        wave = shlex.join([state["python"], str(SCRIPT), "wave"])
        return f"""阅读 `{spec}` 和同目录的 `task_context.json`，从零实现 RealBench 模块 `{state['top_module']}`。直接执行任务，不进入 Plan 模式等待确认。

固定目标模块名、端口、参数和时序语义；只生成目标及必要的私有 helper。验证环境提供的 external_modules 不得重新生成或覆盖。交付使用 Verilog（不使用 SystemVerilog 专属语法），RTL/头文件全部放在 `{workspace / 'rtl'}`。宏头文件和依赖接口在公开输入中，允许复制未修改的宏头文件。

允许读取任务资料仅限 `{input_dir}`、`{workspace}`、本次验证发布的日志/结果/波形；不得读取官方 RTL、oracle/build、其他目录的代码或历史实验，不搜索互联网。原输入和验证入口不得修改，testbench 不放入交付目录。

分析接口、数据与控制流程后编码，然后运行统一验证入口：
{command}
根据编译错误、mismatch、首次失败和波形定位根因，最多进行 {MODULE_REPAIR_LIMIT} 轮修复。修复必须符合 spec，禁止针对固定测试输入、周期或随机种子硬编码。
框架强制限制为首次提交加 {MODULE_REPAIR_LIMIT} 次修订。未修改 RTL 的重复验证复用结果，不占修订次数；达到上限后框架停止 Agent，并对最后获准版本独立复验。不要绕过统一验证入口。

验证打印本轮工件目录。波形工具（时间使用 VCD ticks，先检查 timescale）：
{wave} --check-dir <本轮工件目录> --mode signals
{wave} --check-dir <本轮工件目录> --mode probe --signals <完整信号路径...> --time-range <起点> <终点>
{wave} --check-dir <本轮工件目录> --mode first-divergence

持续将设计、生成文件、修复依据与验证结果写入 `{attempt / 'process.md'}`。最后报告修复轮数及有证据的验证结果。
"""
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
            shutil.copytree(inputs / "rtl_dataset" / state["task"] / "verify_test", proxy,
                            dirs_exist_ok=bool(state.get("continued_at")))
            write_launcher(proxy / state["verifier_name"], descriptor, python, SCRIPT, history)
            if state.get("task_level") == "module":
                public = inputs / "rtl_dataset" / state["task"]
                desc = json.loads(descriptor.read_text())
                shutil.copy2(Path(desc["oracle_snapshot"]) / (state["task"] + "_testbench.sv"), proxy / (state["task"] + "_testbench.sv"))
                # Existing Stage5/6 header lookup sees only public macro headers.
                for target in (workspace / "generate/rtl", proxy,
                               runtime / "oracle/e203_hbirdv2" / state["task"] / "verification"):
                    target.mkdir(parents=True, exist_ok=True)
                    for source in public.glob("*.v*"):
                        shutil.copy2(source, target / source.name)
                from zerorepo.rtl_impl.module_planner.agents.global_defines import write_global_defines_manifest
                headers = list(public.glob("*.v*"))
                included = {name for source in headers for name in __import__('re').findall(r'`include\s+"([^"]+)"', source.read_text())}
                write_global_defines_manifest(workspace_root=workspace, output_root=workspace, entries=[
                    {"name": source.name, "module": source.stem, "source": str(source),
                     "workspace_path": str(workspace / "generate/rtl" / source.name),
                     "mode": "frozen_module_header", "must_include": source.name not in included}
                    for source in headers])
        frozen.setdefault("rtl_debug", {}).update({"oracle_root": str(runtime / "oracle"),
            "toolchain_bin": state.get("toolchain_bin", ""), "codex_use_llm_config": True,
            "codex_model": "", "codex_profile": ""})
        if state.get("task_level") == "module":
            frozen["rtl_debug"]["max_trials"] = min(
                MODULE_REPAIR_LIMIT, int(frozen["rtl_debug"].get("max_trials", MODULE_REPAIR_LIMIT)))
        env.update({"ZEROREPO_CODEX_USE_LLM_CONFIG": "true", "ZEROREPO_CODEX_MODEL": "",
                    "ZEROREPO_CODEX_PROFILE": "", "CODEX_HOME": str(runtime / "codex_home")})
        command = [python, str(ROOT / "main.py"), "--config", str(runtime / "config.yaml"),
                   "--phase", "rtl_planner", "--rtl-spec", state.get("resume_spec_path") or str(inputs / "rtl_dataset" / state["task"] / state["spec_name"]),
                   "--repo", str(workspace), "--checkpoint", str(workspace / "plan/state/kg"),
                   "--rtl-output-dir", str(workspace)]
        if state.get("resume_from") or state.get("in_place_resume"):
            command.append("--resume")
        if state.get("task_level") == "module":
            command.extend(["--rtl-task-context", str(inputs / "rtl_dataset" / state["task"] / "task_context.json")])
            env["ZEROREPO_RTL_MODULE_DESCRIPTOR"] = str(descriptor)
        if state.get("rtl_flow") == "module":
            command.extend(["--rtl-flow", "module"])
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
            home.mkdir(mode=0o700, exist_ok=bool(state.get("continued_at")))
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
        if state.get("in_place_resume") and state.get("resume_phase") != "final_verification":
            session = state.get("continuation_session_id")
            if not session:
                raise ValueError("Codex continuation requires this attempt's persisted session ID")
            # Parent exec options retain sandbox/workspace settings. Resume's
            # own parser accepts the explicit thread and follow-up via stdin.
            command.extend(["resume", session])
            prompt = "继续被中断的原任务，保留现有代码与验证记录，并沿用剩余修复预算。先确认上次工具操作的完成状态，再从中断处继续。不要重新开始任务。"
        command.append("-")
        stdin = prompt
        ignored = ["temperature", "top_p", "max_tokens", "stop", "stream", "stream_include_usage"]
    elif agent == "claude_code":
        home = runtime / "claude_home"
        if not dry_run:
            home.mkdir(mode=0o700, exist_ok=bool(state.get("continued_at")))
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
        if state.get("in_place_resume") and state.get("resume_phase") != "final_verification":
            command.extend(["--resume", state["continuation_session_id"]])
            stdin = "继续被中断的原任务，沿用现有工作目录、验证记录和剩余预算。"
        ignored = ["temperature", "top_p", "stop", "stream", "stream_include_usage"]
    else:
        values = {"python": python, "model": llm["model"], "base_url": llm.get("base_url") or "",
                  "workspace": str(workspace), "rtl_dir": str(workspace / "rtl"),
                  "input_dir": str(inputs), "spec": str(inputs / "rtl_dataset" / state["task"] / state["spec_name"]),
                  "prompt_file": str(attempt / "prompt.txt"), "process_file": str(attempt / "process.md"),
                  "verify_script": str(inputs / "verify.py")}
        key = "resume_command" if state.get("in_place_resume") and state.get("resume_phase") != "final_verification" else "command"
        command = [item.format_map(values) for item in options[key]]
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
