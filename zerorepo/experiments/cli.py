"""Public CLI plus internal worker/verifier subprocess entrypoints."""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import shlex
import sys
import time

from .adapters import prepare
from .common import ACTIVE, ROOT, config_fingerprint, is_alive, protect_config, read_json, redact, slug, atomic_json
from .config import BUILTINS, discover_tasks, load_config, preflight, python_binary
from .runner import batch_states, controller_lock, create_batch, make_attempt, schedule, worker, write_summary
from .verification import verify


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="按模型和 Agent 组织、运行和监测 RTL 批量实验")
    sub = cli.add_subparsers(dest="action", required=True, metavar="{list,run,status,watch,retry}")
    listing = sub.add_parser("list", help="列出任务和 Agent")
    listing.add_argument("--dataset", type=Path, default=ROOT / "rtl_dataset")
    listing.add_argument("--config", type=Path)
    run = sub.add_parser("run", help="创建并执行新批次")
    run.add_argument("--tasks", nargs="+", required=True, help="任务目录名，或 all")
    run.add_argument("--agents", nargs="+", default=["zerorepo"])
    run.add_argument("--repeats", type=int, default=1)
    run.add_argument("--concurrency-per-task", type=int, default=1, choices=range(1, 6))
    run.add_argument("--dataset", type=Path, default=ROOT / "rtl_dataset")
    run.add_argument("--config", type=Path, default=ROOT / "configs/zerorepo_config.yaml")
    run.add_argument("--output-root", type=Path, default=ROOT / "rtl_experiments")
    run.add_argument("--poll-interval", type=float, default=5)
    run.add_argument("--stall-seconds", type=float, default=1800)
    run.add_argument("--timeout-seconds", type=float, default=None, help="整次实验硬时限，默认不设置")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--json", action="store_true", help="dry-run 输出 JSON")
    for action in ("status", "watch", "retry"):
        command = sub.add_parser(action, help={"status": "查看批次状态和结果", "watch": "持续监测批次", "retry": "手动重试失败或中断实验"}[action])
        command.add_argument("--batch", required=True, help="批次 ID 或 _batches 下的批次目录")
        command.add_argument("--output-root", type=Path, default=ROOT / "rtl_experiments")
        if action == "retry":
            command.add_argument("--run-ids", nargs="+", help="默认重试所有失败、中断、取消或阻塞的实验")
            command.add_argument("--config", type=Path, help="默认重新读取原 YAML；允许更换密钥，其他配置须一致")
        else:
            command.add_argument("--json", action="store_true")
        if action == "watch":
            command.add_argument("--interval", type=float, default=5)
    internal = sub.add_parser("_worker", help=argparse.SUPPRESS)
    internal.add_argument("state", type=Path)
    internal = sub.add_parser("_verify", help=argparse.SUPPRESS)
    internal.add_argument("descriptor", type=Path)
    internal.add_argument("rtl", type=Path)
    internal.add_argument("output", type=Path)
    sub._choices_actions = [choice for choice in sub._choices_actions if not choice.dest.startswith("_")]
    return cli


def batch_path(value: str, output: Path) -> Path:
    candidate = Path(value).expanduser()
    if (candidate / "manifest.json").is_file():
        return candidate.resolve()
    if Path(value).name != value or value in {".", ".."}:
        raise ValueError("--batch must be a batch ID or an existing batch directory")
    return output.resolve() / "_batches" / value


def positive(value: float | None, name: str) -> None:
    if value is not None and (not math.isfinite(value) or value <= 0):
        raise ValueError(f"{name} must be positive and finite")


def show_status(batch: Path, as_json: bool) -> tuple[dict, list[dict]]:
    manifest, states = batch_states(batch)
    # Workers survive a lost scheduler; regenerate reports from their latest
    # records so an independent watch also keeps JSON/CSV results up to date.
    write_summary(batch)
    if as_json:
        print(json.dumps({"batch_id": manifest["batch_id"], "runs": states}, ensure_ascii=False), flush=True)
    else:
        print(f"Batch: {manifest['batch_id']} | model={manifest['model']} | total={len(states)}", flush=True)
        for state in states:
            warning_names = {"controller_lost": "[调度器失联]", "stalled": "[疑似停滞]",
                             "worker_heartbeat_stale": "[Worker 心跳过期]", "controller_heartbeat_stale": "[调度器心跳过期]"}
            warning = " ".join(warning_names[w] for w in state.get("warnings", []))
            alert = "[实验中断] " if state["execution_status"] in {"interrupted", "error", "timed_out"} else ""
            print(f"{alert}{state['run_id']} attempt={state['attempt']} "
                  f"{state['execution_status']} / {state['evaluation_status']} {warning} {state.get('reason', '')}", flush=True)
            if alert or warning or state["execution_status"] == "blocked":
                print(f"  logs: {Path(state['directory']) / 'logs'}", flush=True)
        print(f"Summary: {batch / 'summary.csv'}", flush=True)
    return manifest, states


def dry_run(args, config, tasks, report) -> int:
    batch_id = "<batch_id>"
    frozen, credentials = protect_config(config)
    previews = []
    for repeat in range(1, args.repeats + 1):
        for agent in args.agents:
            for name, task in tasks.items():
                directory = args.output_root.resolve() / slug(config["llm"]["model"]) / agent / batch_id / name / f"run_{repeat:03d}" / "attempt_001"
                state = {"directory": str(directory), "task": name, "agent": agent, "batch_id": batch_id,
                         "run_id": f"{name}--{agent}--{repeat:03d}", "attempt": 1, "repeat": repeat,
                         "spec_name": Path(task["spec"]).name, "verifier_name": Path(task["verifier"]).name,
                         "python": python_binary(config), "toolchain_bin": report["toolchain_bin"],
                         "agent_binary": report["agents"][agent].get("executable"),
                         "task_descriptor": str(args.output_root.resolve() / "_batches" / batch_id / "tasks" / (name + ".json"))}
                errors = [*report["agents"][agent]["errors"], *report["tasks"][name]["errors"]]
                try:
                    launch = prepare(state, config, dry_run=True)
                    command = launch["command"]
                except (ValueError, KeyError) as exc:
                    command = []
                    errors.append(str(exc))
                previews.append({"run_id": state["run_id"], "directory": str(directory), "command": command, "errors": errors})
    result = {"model": config["llm"]["model"], "total": len(previews),
              "concurrency_per_task": args.concurrency_per_task,
              "maximum_total_concurrency": len(tasks) * args.concurrency_per_task,
              "preflight": report, "runs": previews}
    text = json.dumps(result, ensure_ascii=False, indent=2) if args.json else (
        f"Dry run: model={result['model']} experiments={len(previews)} "
        f"concurrency-per-task={args.concurrency_per_task}\n" + "\n".join(
            f"{row['run_id']}\n  output: {row['directory']}\n  command: {shlex.join(row['command'])}\n"
            + ("  BLOCKED: " + "; ".join(row["errors"]) if row["errors"] else "  READY") for row in previews))
    print(redact(text, credentials.values()))
    return 1 if any(row["errors"] for row in previews) else 0


def retry(args) -> int:
    batch = batch_path(args.batch, args.output_root)
    with controller_lock(batch):
        manifest, states = batch_states(batch)
        controller = read_json(batch / "controller.json", {})
        if is_alive(controller.get("identity")) and controller.get("status") == "running":
            raise ValueError("Batch scheduler is still running; monitor it with watch")
        if any(s["execution_status"] in ACTIVE and is_alive(s.get("worker_identity")) for s in states):
            raise ValueError("Batch still has live workers; watch them until they finish before retrying")
        config_path = (args.config or Path(manifest["config_source"])).resolve()
        config = load_config(config_path)
        frozen, credentials = protect_config(config)
        if config_fingerprint(config) != manifest["config_fingerprint"]:
            raise ValueError("Retry requires the same model and experiment configuration; start a new batch for changed settings")
        # A formerly unset credential may now be available. Refresh only its
        # env reference in the frozen config; the non-secret fingerprint is fixed.
        import yaml
        (batch / "config.yaml").write_text(yaml.safe_dump(frozen, allow_unicode=True), encoding="utf-8")
        eligible = {s["run_id"] for s in states if s["execution_status"] != "completed" or s["evaluation_status"] != "pass"}
        selected = set(args.run_ids) if args.run_ids else eligible
        if not selected:
            print("No failed/interrupted experiments to retry.")
            return 0
        if selected - eligible:
            raise ValueError("Unknown or already successful run IDs: " + ", ".join(sorted(selected - eligible)))
        tasks = {}
        preflight_config = deepcopy(config)
        for record in manifest["runs"]:
            if record["run_id"] not in selected:
                continue
            desc = read_json(Path(record["task_descriptor"]))
            name = record["task"]
            tasks[name] = {"name": name, "directory": desc["snapshot"], "verifier": desc["verifier"],
                           "spec": str(Path(desc["snapshot"]) / record["spec_name"])}
            preflight_config.setdefault("experiments", {}).setdefault("tasks", {}).setdefault(name, {})["reference_dir"] = desc.get("reference_dir")
        agents = list(dict.fromkeys(s["agent"] for s in states if s["run_id"] in selected))
        report = preflight(preflight_config, tasks, agents)
        for record in manifest["runs"]:
            if record["run_id"] in selected:
                make_attempt(batch, manifest, record, config, report)
        manifest["preflight"] = report
        atomic_json(batch / "manifest.json", manifest)
        return schedule(batch, credentials, lock_held=True)


def main(argv=None) -> int:
    cli = parser()
    args = cli.parse_args(argv)
    secrets = []
    try:
        if args.action == "_worker":
            return worker(args.state.resolve())
        if args.action == "_verify":
            output, rtl, descriptor = args.output.resolve(), args.rtl.resolve(), args.descriptor.resolve()
            output.mkdir(parents=True, exist_ok=True)
            os.chdir(output)
            result = verify(descriptor, rtl, output)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["status"] == "pass" else 1
        if args.action == "list":
            for name, task in discover_tasks(args.dataset.resolve()).items():
                print(f"{name}: {task['spec']}")
            agents = list(BUILTINS)
            if args.config:
                agents.extend(name for name in load_config(args.config).get("experiments", {}).get("agents", {}) if name not in agents)
            print("Agents: " + ", ".join(agents))
            return 0
        if args.action == "run":
            if args.repeats < 1:
                raise ValueError("--repeats must be >= 1")
            for value, name in ((args.poll_interval, "--poll-interval"), (args.stall_seconds, "--stall-seconds"),
                                (args.timeout_seconds, "--timeout-seconds")):
                positive(value, name)
            args.agents = list(dict.fromkeys(args.agents))
            available = discover_tasks(args.dataset.resolve())
            if "all" in args.tasks and args.tasks != ["all"]:
                raise ValueError("Use --tasks all by itself")
            unknown = set(args.tasks) - available.keys() - {"all"}
            if unknown:
                raise ValueError("Unknown tasks: " + ", ".join(sorted(unknown)))
            tasks = available if args.tasks == ["all"] else {name: available[name] for name in dict.fromkeys(args.tasks)}
            if not tasks:
                raise ValueError("No tasks discovered")
            config = load_config(args.config.resolve())
            _, credentials = protect_config(config)
            secrets = list(credentials.values())
            report = preflight(config, tasks, args.agents)
            if args.dry_run:
                return dry_run(args, config, tasks, report)
            batch, credentials = create_batch(args.config.resolve(), config, tasks, args.agents, args.repeats,
                args.concurrency_per_task, args.output_root.resolve(), report, args.poll_interval, args.stall_seconds, args.timeout_seconds)
            print(f"Batch: {batch.name}\nMonitor: {shlex.join([sys.executable, str(ROOT / 'scripts/run_rtl_experiments.py'), 'watch', '--batch', str(batch)])}", flush=True)
            return schedule(batch, credentials)
        if args.action == "retry":
            return retry(args)
        batch = batch_path(args.batch, args.output_root)
        if args.action == "status":
            _, states = show_status(batch, args.json)
            return 1 if any(s["execution_status"] in {"interrupted", "error", "timed_out", "blocked"} for s in states) else 0
        positive(args.interval, "--interval")
        while True:
            _, states = show_status(batch, args.json)
            active = any(s["execution_status"] in ACTIVE for s in states)
            controller = read_json(batch / "controller.json", {})
            queued = any(s["execution_status"] == "queued" for s in states)
            if not active and (not queued or not is_alive(controller.get("identity"))):
                return 1 if any(s["execution_status"] != "completed" or s["evaluation_status"] != "pass" for s in states) else 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, KeyError) as exc:
        print("Error: " + redact(str(exc), secrets), file=sys.stderr)
        return 2
