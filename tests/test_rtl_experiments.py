"""No paid models: exercise real scheduler/worker/verification subprocesses."""
from __future__ import annotations

from copy import deepcopy
import importlib.util
import json
import logging
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import time
import tomllib

import pytest
import yaml

from zerorepo.experiments import adapters
from zerorepo.experiments.cli import main
from zerorepo.experiments.common import (ROOT, SCRIPT, digest, is_alive, process_identity,
                                         protect_config, read_json, slug, tree_fingerprint, atomic_json, config_fingerprint)
from zerorepo.experiments.config import discover_tasks, load_config, check_neo4j, preflight
from zerorepo.experiments.runner import batch_states, observed_state
from zerorepo.experiments.verification import inspect_task, prepare_module

FAKE_AGENT = '''from pathlib import Path
import json, os, sys, time
rtl, spec = Path(sys.argv[1]), Path(sys.argv[2])
task = spec.parent.name
with open(os.environ["EVENTS"], "a") as stream:
    stream.write(json.dumps({"event":"start", "task":task, "time":time.time(), "pid":os.getpid(), "model":os.environ["RTL_EXPERIMENT_MODEL"]})+"\\n")
print("credential="+os.environ["RTL_EXPERIMENT_API_KEY"], flush=True)
gate = os.environ.get("GATE")
while gate and not Path(gate).exists():
    time.sleep(.05)
time.sleep(.15)
rtl.mkdir(exist_ok=True)
(rtl/"dut.v").write_text("module dut; endmodule // " + ("FAIL" if task == "bad" else "PASS"))
with open(os.environ["EVENTS"], "a") as stream:
    stream.write(json.dumps({"event":"end", "task":task, "time":time.time(), "pid":os.getpid()})+"\\n")
'''


@pytest.fixture
def sandbox(tmp_path):
    dataset = tmp_path / "dataset"
    for task in ("good", "bad"):
        root = dataset / task
        (root / "verify_test").mkdir(parents=True)
        (root / "spec.md").write_text("Build a dut module.")
        (root / "verify_test/check_verify.py").write_text('''from pathlib import Path
def verify_system(generated_dir):
    text = (Path(generated_dir)/"dut.v").read_text()
    print("PASS printed to stdout is not a verdict")
    return "// PASS" in text, "functional result"
''')
    fake = tmp_path / "fake_agent.py"
    fake.write_text(FAKE_AGENT)
    tools = tmp_path / "tools"
    tools.mkdir()
    verilator = tools / "verilator"
    verilator.write_text("#!/bin/sh\necho 'Verilator fake'\n")
    verilator.chmod(0o755)
    config = {"llm": {"provider": "openai", "model": "test/model", "base_url": "https://example.invalid/v1",
                       "api_key": "test-only-credential", "reasoning_effort": "high", "temperature": .6},
              "rtl_debug": {"enabled": False},
              "experiments": {"toolchain_bin": str(tools), "agents": {
                  name: {"command": ["{python}", str(fake), "{rtl_dir}", "{spec}"],
                         "env": {"EVENTS": str(tmp_path / "events.jsonl")}}
                  for name in ("fake_a", "fake_b")}}}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    return {"root": tmp_path, "dataset": dataset, "config": config, "path": path,
            "output": tmp_path / "output", "events": tmp_path / "events.jsonl"}


def command(sandbox, *extra):
    return [sys.executable, str(SCRIPT), "run", "--dataset", str(sandbox["dataset"]),
            "--config", str(sandbox["path"]), "--output-root", str(sandbox["output"]),
            "--poll-interval", ".05", "--tasks", "good", "--agents", "fake_a", *extra]


def run(command, timeout=120):
    return subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=timeout)


def batch(sandbox):
    return next((sandbox["output"] / "_batches").iterdir())


def interrupted_zerorepo_batch(sandbox, repeats=1):
    """A real scheduler/worker test whose main.py entry uses a free local stub."""
    from zerorepo.experiments.runner import create_batch
    launcher = sandbox["root"] / "python_stub"
    launcher.write_text(f'''#!{sys.executable}
import os, sys
from pathlib import Path
if len(sys.argv)>1 and Path(sys.argv[1]).name=='main.py':
    assert '--resume' in sys.argv
    workspace=Path(sys.argv[sys.argv.index('--rtl-output-dir')+1])
    assert (workspace/'plan/sentinel').read_text()=='saved planning'
    (workspace/'plan/sentinel').write_text('continued planning')
    rtl=workspace/'generate/rtl'
    rtl.mkdir(parents=True,exist_ok=True)
    (rtl/'dut.v').write_text('module dut; endmodule // PASS')
else:
    os.execv({sys.executable!r},[{sys.executable!r},*sys.argv[1:]])
''')
    launcher.chmod(0o755)
    config = deepcopy(sandbox["config"])
    config["experiments"]["python"] = str(launcher)
    sandbox["path"].write_text(yaml.safe_dump(config))
    config = load_config(sandbox["path"])
    tasks = {"good": discover_tasks(sandbox["dataset"])["good"]}
    report = preflight(config, tasks, ["zerorepo"])
    directory, _ = create_batch(sandbox["path"], config, tasks, ["zerorepo"], repeats, 3,
        sandbox["output"], report, .05, 1800, None)
    manifest = read_json(directory / "manifest.json")
    for record in manifest["runs"]:
        attempt = Path(record["directory"])
        (attempt / "workspace/plan").mkdir()
        (attempt / "workspace/plan/sentinel").write_text("saved planning")
        state = read_json(attempt / "experiment.json")
        state["execution_status"] = "interrupted"
        atomic_json(attempt / "experiment.json", state)
    return directory, config


def test_resume_continues_three_runs_with_new_budgets_and_preserves_history(sandbox):
    directory, config = interrupted_zerorepo_batch(sandbox, repeats=3)
    original = read_json(directory / "manifest.json")
    frozen = (directory / "config.yaml").read_bytes()
    states = [read_json(Path(r["directory"]) / "experiment.json") for r in original["runs"]]
    config["rtl_module_planner"] = {"generation_contracts": {"fragment_repair_attempts": 1}}
    sandbox["path"].write_text(yaml.safe_dump(config))
    argv = [sys.executable, str(SCRIPT), "resume", "--checkpoint", "--batch", str(directory)]
    preview = run([*argv, "--dry-run"])
    assert preview.returncode == 0, preview.stdout + preview.stderr
    assert len(json.loads(preview.stdout)["runs"]) == 3
    assert read_json(directory / "manifest.json") == original
    assert not list(directory.glob("config_resume_*.yaml"))
    result = run(argv)
    assert result.returncode == 0, result.stdout + result.stderr
    manifest, latest = batch_states(directory)
    assert manifest["concurrency_per_task"] == 3
    assert all(s["evaluation_status"] == "pass" and s["attempt"] == 2 for s in latest)
    assert (directory / "config.yaml").read_bytes() == frozen
    for old, state in zip(states, latest):
        previous, attempt = Path(old["directory"]), Path(state["directory"])
        assert read_json(previous / "experiment.json") == old
        assert (previous / "workspace/plan/sentinel").read_text() == "saved planning"
        assert (attempt / "workspace/plan/sentinel").read_text() == "continued planning"
        assert state["resume_from"] == str(previous)
        assert state["command"][-1] == "--resume"
        assert state["resume_spec_path"].startswith(str(previous / "input"))
        assert str(attempt / "workspace") in state["command"]
        assert state["config_fingerprint"] == config_fingerprint(load_config(sandbox["path"]))
        assert "test-only-credential" not in Path(state["config"]).read_text()


@pytest.mark.parametrize("field,value", [("model", "different"), ("temperature", .2), ("max_tokens", 123)])
def test_resume_rejects_model_parameter_changes_before_creating_attempt(sandbox, field, value):
    directory, config = interrupted_zerorepo_batch(sandbox)
    manifest = read_json(directory / "manifest.json")
    config["llm"][field] = value
    sandbox["path"].write_text(yaml.safe_dump(config))
    result = run([sys.executable, str(SCRIPT), "resume", "--checkpoint", "--batch", str(directory), "--dry-run"])
    assert result.returncode == 2 and "same model" in result.stderr
    assert read_json(directory / "manifest.json") == manifest


def test_resume_rejects_modified_input_snapshot(sandbox):
    directory, _ = interrupted_zerorepo_batch(sandbox)
    manifest = read_json(directory / "manifest.json")
    original = Path(manifest["runs"][0]["directory"])
    (original / "input/rtl_dataset/good/spec.md").write_text("different input")
    result = run([sys.executable, str(SCRIPT), "resume", "--checkpoint", "--batch", str(directory), "--dry-run"])
    assert result.returncode == 2 and "input snapshot changed" in result.stderr
    assert len(read_json(directory / "manifest.json")["runs"][0]["attempts"]) == 1


def test_resume_rejects_live_agent_even_when_state_says_interrupted(sandbox):
    directory, _ = interrupted_zerorepo_batch(sandbox)
    manifest = read_json(directory / "manifest.json")
    path = Path(manifest["runs"][0]["directory"]) / "experiment.json"
    state = read_json(path)
    state["agent_identity"] = process_identity()
    atomic_json(path, state)
    result = run([sys.executable, str(SCRIPT), "resume", "--checkpoint", "--batch", str(directory), "--dry-run"])
    assert result.returncode == 2 and "live experiment processes" in result.stderr
    assert read_json(directory / "manifest.json") == manifest


def until(predicate, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.05)
    raise AssertionError("Condition did not become true")


def active_worker(sandbox):
    directories = list((sandbox["output"] / "_batches").glob("*/manifest.json"))
    if not directories:
        return None
    manifest, states = batch_states(directories[0].parent)
    return next((s for s in states if s.get("agent_identity") and is_alive(s["agent_identity"])), None)


def test_discovery_and_nonmutating_dry_run(sandbox, capsys):
    assert len(discover_tasks(ROOT / "rtl_dataset")) == 9
    code = main(command(sandbox)[2:] + ["--dry-run", "--json", "--repeats", "2"])
    report = json.loads(capsys.readouterr().out)
    assert code == 0 and report["total"] == 2
    assert report["runs"][0]["command"][0] == sys.executable
    assert "test-only-credential" not in json.dumps(report)
    assert not sandbox["output"].exists()


def test_real_scheduler_isolation_per_task_concurrency_and_verdict(sandbox):
    # Hold the first wave until all four permitted workers have entered the
    # fake agent. A 150ms task is too short to prove overlap under cold imports.
    gate = sandbox['root'] / 'concurrency_gate'
    for name in ('fake_a', 'fake_b'):
        sandbox['config']['experiments']['agents'][name]['env']['GATE'] = str(gate)
    sandbox['path'].write_text(yaml.safe_dump(sandbox['config']))
    process = subprocess.Popen(command(sandbox, '--tasks', 'good', 'bad', '--agents', 'fake_a', 'fake_b',
        '--repeats', '2', '--concurrency-per-task', '2'), cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        until(lambda: sandbox['events'].is_file() and sandbox['events'].read_text().count('"event": "start"') >= 4)
    finally:
        gate.touch()
        stdout, stderr = process.communicate(timeout=120)
    result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
    assert result.returncode == 1, result.stderr + result.stdout
    directory = batch(sandbox)
    manifest, states = batch_states(directory)
    assert len(states) == 8
    assert all(s["execution_status"] == "completed" for s in states)
    assert all(s["evaluation_status"] == ("pass" if s["task"] == "good" else "fail") for s in states)
    assert len({s["directory"] for s in states}) == 8
    for state in states:
        path = Path(state["directory"])
        assert path.relative_to(sandbox["output"]).parts[:2] == (slug("test/model"), state["agent"])
        assert (path / "workspace/rtl/dut.v").is_file()
        assert (path / "verification/final/result/evaluation.json").is_file()
        assert "<redacted>" in (path / "logs/stdout.log").read_text()
        assert "test-only-credential" not in (path / "runtime/config.yaml").read_text()
    events = [json.loads(line) for line in sandbox["events"].read_text().splitlines()]
    running, peaks = {"good": 0, "bad": 0}, {"good": 0, "bad": 0}
    global_peak = 0
    for event in sorted(events, key=lambda e: e["time"]):
        running[event["task"]] += 1 if event["event"] == "start" else -1
        peaks[event["task"]] = max(peaks[event["task"]], running[event["task"]])
        global_peak = max(global_peak, sum(running.values()))
        assert 0 <= running[event["task"]] <= 2
        if event["event"] == "start":
            assert event["model"] == "test/model"
    assert max(peaks.values()) == 2 and global_peak > 2
    assert read_json(directory / "summary.json")["evaluation_counts"] == {"pass": 4, "fail": 4}
    assert (directory / "summary.csv").read_text().count("\n") == 9
    assert "test-only-credential" not in (directory / "manifest.json").read_text()


def test_killed_worker_alert_stall_and_explicit_retry_preserves_history(sandbox):
    gate = sandbox["root"] / "gate"
    sandbox["config"]["experiments"]["agents"]["fake_a"]["env"]["GATE"] = str(gate)
    sandbox["path"].write_text(yaml.safe_dump(sandbox["config"]))
    process = subprocess.Popen(command(sandbox, "--stall-seconds", ".2"), cwd=ROOT,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        state = until(lambda: active_worker(sandbox))
        until(lambda: (Path(state["directory"]) / "logs/stdout.log").exists())
        time.sleep(.3)
        os.kill(state["worker_identity"]["pid"], signal.SIGKILL)
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 1, stderr
        assert "实验中断" in stdout and "疑似停滞" in stdout
        until(lambda: not is_alive(state["agent_identity"]))
        old = read_json(Path(state["directory"]) / "experiment.json")
        assert old["execution_status"] == "interrupted"
        gate.touch()
        retry = run([sys.executable, str(SCRIPT), "retry", "--batch", str(batch(sandbox))])
        assert retry.returncode == 0, retry.stderr + retry.stdout
        _, states = batch_states(batch(sandbox))
        assert states[0]["attempt"] == 2 and states[0]["evaluation_status"] == "pass"
        assert read_json(Path(state["directory"]) / "experiment.json") == old
    finally:
        if process.poll() is None:
            process.terminate()
            process.communicate(timeout=20)


def test_ctrl_c_cleans_agent_and_cancels_queue(sandbox):
    gate = sandbox["root"] / "gate"
    sandbox["config"]["experiments"]["agents"]["fake_a"]["env"]["GATE"] = str(gate)
    sandbox["path"].write_text(yaml.safe_dump(sandbox["config"]))
    process = subprocess.Popen(command(sandbox, "--repeats", "2"), cwd=ROOT,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        state = until(lambda: active_worker(sandbox))
        process.send_signal(signal.SIGINT)
        stdout, stderr = process.communicate(timeout=25)
        assert process.returncode == 130, stderr + stdout
        assert not is_alive(state["agent_identity"])
        _, states = batch_states(batch(sandbox))
        assert {s["execution_status"] for s in states} == {"interrupted", "cancelled"}
    finally:
        if process.poll() is None:
            process.terminate()
            process.communicate(timeout=20)


def test_monitor_recognizes_controller_loss_and_worker_finishes_independently(sandbox):
    gate = sandbox["root"] / "gate"
    sandbox["config"]["experiments"]["agents"]["fake_a"]["env"]["GATE"] = str(gate)
    sandbox["path"].write_text(yaml.safe_dump(sandbox["config"]))
    process = subprocess.Popen(command(sandbox), cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    state = None
    try:
        state = until(lambda: active_worker(sandbox))
        process.kill()
        process.wait(timeout=5)
        _, states = batch_states(batch(sandbox))
        assert "controller_lost" in states[0]["warnings"]
        assert states[0]["execution_status"] == "running"
        gate.touch()
        until(lambda: read_json(Path(state["directory"]) / "experiment.json").get("evaluation_status") == "pass")
        status = run([sys.executable, str(SCRIPT), "status", "--batch", str(batch(sandbox)), "--json"])
        assert json.loads(status.stdout)["runs"][0]["execution_status"] == "completed"
        assert read_json(batch(sandbox) / "summary.json")["execution_counts"] == {"completed": 1}
    finally:
        gate.touch()
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=20)
        if state:
            until(lambda: not is_alive(state.get("worker_identity")))


def test_model_slugs_credentials_and_pid_reuse():
    assert slug("deepseek-flash") == "deepseek-flash"
    assert slug("vendor/model") != slug("vendor_model")
    safe, env = protect_config({"llm": {"api_key": "secret-key", "max_tokens": 65536}, "password": "password-value"})
    assert safe["llm"]["max_tokens"] == 65536
    assert "secret-key" not in json.dumps(safe) and len(env) == 2
    assert config_fingerprint({"api_key": None}) == config_fingerprint({"api_key": "rotated-key"})
    identity = process_identity()
    assert is_alive(identity)
    assert not is_alive({**identity, "start_ticks": "invalid"})
    observed = observed_state({"execution_status": "running", "worker_identity": {**identity, "start_ticks": "invalid"}},
                              {}, time.time(), 5, 1800)
    assert observed["execution_status"] == "interrupted"


@pytest.mark.parametrize("agent", ["zerorepo", "codex", "claude_code"])
def test_native_adapters_shared_model_private_config_and_prompt(sandbox, agent, monkeypatch):
    config = load_config(sandbox["path"])
    config.setdefault("rtl_debug", {})["max_trials"] = 30
    config["llm"].update(model="deepseek-flash", base_url="https://api.deepseek.com")
    directory = sandbox["root"] / agent
    for folder in ("workspace/rtl", "runtime", "input/rtl_dataset/good/verify_test", "logs"):
        (directory / folder).mkdir(parents=True)
    monkeypatch.setenv("OPENAI_MODEL", "wrong-model")
    monkeypatch.setenv("ZEROREPO_CODEX_MODEL", "wrong-model")
    state = {"directory": str(directory), "python": sys.executable, "agent": agent, "task": "good", "repeat": 1,
             "attempt": 1, "batch_id": "batch", "run_id": "good--"+agent+"--001", "spec_name": "spec.md",
             "verifier_name": "check_verify.py", "task_descriptor": str(directory / "descriptor.json"),
             "toolchain_bin": config["experiments"]["toolchain_bin"]}
    launch = adapters.prepare(state, config)
    assert "wrong-model" not in json.dumps(launch["command"])
    assert "test-only-credential" not in json.dumps(launch["command"])
    assert "test-only-credential" not in (directory / "runtime/config.yaml").read_text()
    prompt = (directory / "prompt.txt").read_text()
    assert "30 轮" in prompt and str(directory / "workspace/rtl") in prompt
    assert yaml.safe_load((directory / "runtime/config.yaml").read_text())["rtl_debug"]["max_trials"] == 30
    assert "process.md" in prompt and "SystemVerilog" in prompt
    if agent == "codex":
        settings = tomllib.loads((directory / "runtime/codex_home/config.toml").read_text())
        assert settings["model"] == "deepseek-flash"
        assert settings["model_providers"][settings["model_provider"]]["wire_api"] == "responses"
    elif agent == "claude_code":
        assert launch["env"]["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"
        assert launch["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "deepseek-flash"
    else:
        assert "--rtl-output-dir" in launch["command"]


def test_main_output_flag_requires_single_planner_spec(monkeypatch):
    spec = importlib.util.spec_from_file_location("experiment_main_test", ROOT / "main.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    base = ["main.py", "--config", "config.yaml", "--repo", "target", "--checkpoint", "checkpoint"]
    monkeypatch.setattr(sys, "argv", base + ["--rtl-output-dir", "output"])
    with pytest.raises(SystemExit):
        entry.parse_args()
    monkeypatch.setattr(sys, "argv", base + ["--phase", "rtl_planner", "--rtl-spec", "spec.md", "--rtl-output-dir", "output"])
    assert entry.parse_args().rtl_output_dir == "output"


def test_native_cli_commands_and_final_messages_without_model_requests(sandbox):
    native = sandbox["root"] / "native_cli"
    native.write_text(f"#!{sys.executable}\n" + '''import json, os, sys, tomllib
from pathlib import Path
if "--version" in sys.argv:
    print("fake native 1.0"); raise SystemExit(0)
if "--help" in sys.argv:
    print("--bare --ignore-user-config"); raise SystemExit(0)
prompt = sys.stdin.read()
assert "30 轮" in prompt
for i, arg in enumerate(sys.argv):
    if arg == "-c":
        tomllib.loads(sys.argv[i+1])
Path("rtl/dut.v").write_text("module dut; endmodule // PASS")
result = "修复轮数：2\\nVerified."
if "--output-last-message" in sys.argv:
    Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(result)
print(json.dumps({"type":"result","subtype":"success","result":result,"modelUsage":{"deepseek-flash":{}},"usage":{"output_tokens":10}},ensure_ascii=False))
''')
    native.chmod(0o755)
    sandbox["config"]["llm"].update(model="deepseek-flash", base_url="https://api.deepseek.com")
    sandbox["config"]["experiments"]["agents"].update({name: {"binary": str(native)} for name in ("codex", "claude_code")})
    sandbox["path"].write_text(yaml.safe_dump(sandbox["config"]))
    result = run(command(sandbox, "--agents", "codex", "claude_code", "--concurrency-per-task", "2"))
    assert result.returncode == 0, result.stdout + result.stderr
    _, states = batch_states(batch(sandbox))
    assert all(s["evaluation_status"] == "pass" and s["reported_repair_rounds"] == 2 for s in states)
    assert all(s["reported_models"] == ["deepseek-flash"] for s in states)
    assert all((Path(s["directory"]) / "logs/final_message.txt").is_file() for s in states)


def test_explicit_output_routes_main_case_without_default_output(sandbox, monkeypatch):
    spec = importlib.util.spec_from_file_location("experiment_main_route_test", ROOT / "main.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    import zerorepo.rtl_impl.module_planner as planner
    observed = []
    class FakeRunner:
        def __init__(self, **kwargs):
            observed.append(kwargs["output_root"])
    monkeypatch.setattr(planner, "PlannerRunner", FakeRunner)
    monkeypatch.setattr(entry, "_run_rtl_planner_case", lambda *_: None)
    monkeypatch.chdir(sandbox["root"])
    args = type("Args", (), dict(config=str(sandbox["path"]), checkpoint=str(sandbox["root"] / "checkpoint"),
        repo=str(sandbox["root"] / "workspace"), phase="rtl_planner", rtl_spec=str(sandbox["dataset"] / "good/spec.md"),
        rtl_output_dir=str(sandbox["root"] / "workspace"), llm_config=None, log_file=None))()
    logger = logging.getLogger("experiment-output-route-test")
    try:
        assert entry.run_zerorepo(args, logger)
        assert observed == [sandbox["root"] / "workspace"]
        assert not (sandbox["root"] / "rtl_outputs").exists()
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def test_verifier_snapshot_fingerprint_and_tool_error_are_not_pass(sandbox):
    snapshot = sandbox["root"] / "frozen"
    shutil.copytree(sandbox["dataset"] / "good", snapshot)
    script = snapshot / "verify_test/check_verify.py"
    script.write_text("def verify_system(generated_dir):\n    raise FileNotFoundError('missing simulator')\n")
    desc = {"snapshot": str(snapshot), "verifier": str(script), "input_fingerprint": tree_fingerprint(snapshot)}
    descriptor = sandbox["root"] / "descriptor.json"
    atomic_json(descriptor, desc)
    rtl = sandbox["root"] / "rtl"
    rtl.mkdir()
    (rtl / "dut.v").write_text("module dut; endmodule")
    output = sandbox["root"] / "check"
    result = run([sys.executable, str(SCRIPT), "_verify", str(descriptor), str(rtl), str(output)])
    assert result.returncode == 1
    assert read_json(output / "evaluation.json")["status"] == "tool_error"
    script.write_text("def verify_system(generated_dir):\n    return True, 'forged pass'\n")
    output = sandbox["root"] / "tampered-check"
    result = run([sys.executable, str(SCRIPT), "_verify", str(descriptor), str(rtl), str(output)])
    assert result.returncode == 1
    assert "snapshot changed" in read_json(output / "evaluation.json")["message"]


def test_explicit_timeout_does_not_run_forever(sandbox):
    result = run(command(sandbox, "--timeout-seconds", ".001"))
    assert result.returncode == 1, result.stdout + result.stderr
    _, states = batch_states(batch(sandbox))
    assert states[0]["execution_status"] == "timed_out"
    assert states[0]["evaluation_status"] == "not_run"


def test_native_error_event_and_secret_in_final_reply(tmp_path):
    from zerorepo.experiments.runner import native_result
    (tmp_path / "logs").mkdir()
    event = {"type": "result", "subtype": "error_during_execution", "is_error": True,
             "result": "failure with test-secret"}
    (tmp_path / "logs/stdout.log").write_text(json.dumps(event)+"\n")
    state = {"directory": str(tmp_path), "agent": "claude_code"}
    native_result(state, ["test-secret"])
    assert state["native_status"] == "error"
    assert "test-secret" not in (tmp_path / "logs/final_message.txt").read_text()


def test_main_expands_managed_neo4j_credentials_before_service_initialization(sandbox, monkeypatch):
    """Regress the real main -> KG constructor boundary, not just YAML masking."""
    spec = importlib.util.spec_from_file_location("experiment_main_credentials_test", ROOT / "main.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    import zerorepo.rtl_impl.module_planner as planner
    from zerorepo.rtl_impl.rtl_kg_service import RTLKgService
    config = deepcopy(sandbox["config"])
    config["rtl_kg"] = {"enabled": True, "mode": "required", "neo4j": {
        "uri": "bolt://localhost:7687", "user": "neo4j", "password": "test-only-db-password"}}
    frozen, secrets = protect_config(config)
    sandbox["path"].write_text(yaml.safe_dump(frozen))
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)
    observed = []
    monkeypatch.setattr(RTLKgService, "initialize", lambda service: observed.append(service.neo4j_pass))
    class FakeRunner:
        def __init__(self, **kwargs):
            assert kwargs["kg_service"].neo4j_pass == "test-only-db-password"
            assert kwargs["llm_config"].api_key == "test-only-credential"
    monkeypatch.setattr(planner, "PlannerRunner", FakeRunner)
    monkeypatch.setattr(entry, "_run_rtl_planner_case", lambda *_: None)
    args = type("Args", (), dict(config=str(sandbox["path"]), checkpoint=str(sandbox["root"] / "checkpoint"),
        repo=str(sandbox["root"] / "workspace"), phase="rtl_planner", rtl_spec=str(sandbox["dataset"] / "good/spec.md"),
        rtl_output_dir=str(sandbox["root"] / "workspace"), llm_config=None, log_file=None))()
    logger = logging.getLogger("experiment-credential-route-test")
    try:
        assert entry.run_zerorepo(args, logger)
        assert observed == ["test-only-db-password"]
        assert "test-only-db-password" not in sandbox["path"].read_text()
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def test_neo4j_preflight_uses_resolved_password_and_only_read_query(sandbox, monkeypatch):
    from neo4j import GraphDatabase
    calls = []
    class FakeSession:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def run(self, query):
            assert str(query) == "RETURN 1 AS ok"
            assert query.timeout == 30
            calls.append("query")
            return self
        def single(self):
            return {"ok": 1}
    class FakeDriver:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def verify_connectivity(self):
            calls.append("connect")
        def session(self, **kwargs):
            return FakeSession()
    def driver(uri, **kwargs):
        assert kwargs["auth"] == ("neo4j", "test-only-db-password")
        return FakeDriver()
    monkeypatch.setattr(GraphDatabase, "driver", driver)
    config = load_config(sandbox["path"])
    config["rtl_kg"] = {"enabled": True, "mode": "required", "neo4j": {"password": "test-only-db-password"}}
    report = preflight(config, discover_tasks(sandbox["dataset"]), ["zerorepo"])
    assert report["agents"]["zerorepo"]["errors"] == []
    assert report["agents"]["zerorepo"]["dependencies"]["neo4j"]["status"] == "ready"
    assert calls == ["connect", "query"]


@pytest.mark.parametrize("mode,block", [("required", True), ("best_effort", False)])
def test_neo4j_auth_error_blocks_only_required_mode_and_redacts_password(monkeypatch, mode, block):
    from neo4j import GraphDatabase
    from neo4j.exceptions import AuthError
    def driver(*args, **kwargs):
        raise AuthError("invalid credential: test-only-db-password")
    monkeypatch.setattr(GraphDatabase, "driver", driver)
    config = {"rtl_kg": {"enabled": True, "mode": mode, "neo4j": {"password": "test-only-db-password"}}}
    report = check_neo4j(config)
    assert bool(report["errors"]) == block
    assert bool(report["warnings"]) != block
    assert "test-only-db-password" not in json.dumps(report)
    assert "user/password" in str(report)


@pytest.mark.parametrize('phase', ['connect', 'query'])
def test_neo4j_preflight_reconnects_after_transient_session_errors(monkeypatch, phase):
    from neo4j import GraphDatabase
    from neo4j.exceptions import SessionExpired
    calls, sleeps = [], []
    class Driver:
        def __enter__(self):return self
        def __exit__(self, *_):pass
        def verify_connectivity(self):
            if phase == 'connect' and len(calls) < 3:raise SessionExpired('temporary disconnect')
        def session(self):return self
        def run(self, query):
            assert str(query) == 'RETURN 1 AS ok'
            if phase == 'query' and len(calls) < 3:raise SessionExpired('temporary disconnect')
            return self
        def single(self):return {'ok': 1}
    def driver(*a, **k):
        calls.append(1)
        return Driver()
    monkeypatch.setattr(GraphDatabase, 'driver', driver)
    monkeypatch.setattr('zerorepo.experiments.config.time.sleep', sleeps.append)
    report = check_neo4j({'rtl_kg': {'enabled': True}})
    assert report['status'] == 'ready' and not report['errors']
    assert len(calls) == 3 and sleeps == [1, 2]


@pytest.mark.parametrize('mode', ['required', 'optional'])
def test_neo4j_preflight_stops_after_three_connection_failures(monkeypatch, mode):
    from neo4j import GraphDatabase
    from neo4j.exceptions import ServiceUnavailable
    calls, sleeps = [], []
    def driver(*a, **k):
        calls.append(1)
        raise ServiceUnavailable('unavailable test-only-db-password')
    monkeypatch.setattr(GraphDatabase, 'driver', driver)
    monkeypatch.setattr('zerorepo.experiments.config.time.sleep', sleeps.append)
    report = check_neo4j({'rtl_kg': {'enabled': True, 'mode': mode,
        'neo4j': {'password': 'test-only-db-password'}}})
    assert report['status'] == 'unavailable'
    assert bool(report['errors']) == (mode == 'required')
    assert len(calls) == 3 and sleeps == [1, 2]
    assert 'test-only-db-password' not in json.dumps(report)


def test_startup_failure_shows_cause_and_does_not_count_as_functional_failure(sandbox):
    program = sandbox["root"] / "startup_failure.py"
    program.write_text("import sys\nprint('[ERROR] RTL KG initialization failed: simulated Neo4j unavailable; test-only-credential', file=sys.stderr)\nsys.exit(1)\n")
    sandbox["config"]["experiments"]["agents"]["fake_a"]["command"] = ["{python}", str(program)]
    sandbox["path"].write_text(yaml.safe_dump(sandbox["config"]))
    result = run(command(sandbox))
    assert result.returncode == 1
    assert "Neo4j unavailable" in result.stdout
    assert "test-only-credential" not in result.stdout + result.stderr
    _, states = batch_states(batch(sandbox))
    assert states[0]["execution_status"] == "error"
    assert states[0]["evaluation_status"] == "not_run"
    assert states[0]["failure_phase"] == "startup"
    assert not (Path(states[0]["directory"]) / "verification/final").exists()


@pytest.mark.parametrize('mode,blocked', [('required', True), ('optional', False)])
def test_neo4j_transaction_timeout_reports_readiness_instead_of_connection_failure(monkeypatch, mode, blocked):
    from neo4j import GraphDatabase
    from neo4j.exceptions import ClientError
    calls = []
    class Session:
        def __enter__(self):return self
        def __exit__(self, *_):pass
        def run(self, query):
            calls.append((str(query), query.timeout))
            error = ClientError('Transaction timed out: test-only-db-password')
            error._neo4j_code = 'Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration'
            raise error
    class Driver:
        def __enter__(self):return self
        def __exit__(self, *_):pass
        def verify_connectivity(self):calls.append('connected')
        def session(self):return Session()
    monkeypatch.setattr(GraphDatabase, 'driver', lambda *args, **kwargs: Driver())
    config = {'rtl_kg': {'enabled': True, 'mode': mode,
                         'neo4j': {'password': 'test-only-db-password'}}}
    report = check_neo4j(config)
    assert report['status'] == 'unavailable'
    assert bool(report['errors']) == blocked
    assert bool(report['warnings']) != blocked
    message = str(report)
    assert 'accepted the connection' in message and '30s transaction timeout' in message
    assert 'uri is reachable' not in message and 'test-only-db-password' not in message
    assert calls == ['connected', ('RETURN 1 AS ok', 30)]
