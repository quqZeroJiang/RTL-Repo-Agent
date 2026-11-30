#!/usr/bin/env python3
"""Run the adapted original I2C testbench on complete generated RTL.

Official event scheduling is preserved with Icarus/vvp. No reference DUT,
missing-module substitution, or formal verification is used.
Official resources and the explicit adaptation patch are in originals/.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
PREFIX = "I2C"
TOP = "i2c_master_top"
TASK = "i2c_master"
SPEC = "i2c_master_system.md"
TB = "i2c_master_testbench.sv"
EXPECTED_CHECKS = 5
VERSION = "i2c_master-official-icarus-v2"
CASES = {1: "original_repository_testbench"}
EXTENSIONS = {".v", ".sv", ".vh", ".svh", ".inc"}
PROVENANCE = json.loads((HERE / "originals/manifest.json").read_text())
TIMING_RULES = {"official_scl_low", "official_scl_high", "official_start_setup",
                "official_start_hold", "official_stop_setup", "official_tbuf_sta_to_sto"} if PREFIX == "I2C" else set()


def check_resources():
    for relative, expected in PROVENANCE["resources"].items():
        if hashlib.sha256((HERE / relative).read_bytes()).hexdigest() != expected:
            raise ValueError(f"Verification resource differs from manifest: {relative}")


def default_tool(name):
    explicit = os.environ.get(name.upper())
    if explicit:
        return explicit
    installed = shutil.which(name)
    if installed:
        return installed
    for environment in ["codex", "chipverilog-ae", "realbench"]:
        path = Path.home() / "miniconda3/envs" / environment / "bin" / name
        if path.is_file():
            return str(path)
    return name



def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def digest_files(paths, base):
    digest = hashlib.sha256()
    for path in paths:
        digest.update(str(path.relative_to(base)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()



def run_command(command, cwd, timeout):
    env = os.environ.copy()
    env["PATH"] = str(Path(command[0]).resolve().parent) + os.pathsep + env.get("PATH", "")
    with subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace", start_new_session=True) as process:
        timed_out = False
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate()
    return dict(command=command, exit_code=process.returncode, timed_out=timed_out, stdout=stdout, stderr=stderr)


def save_command(output, name, result):
    write_json(output / f"{name}_output.json", result)
    (output / f"{name}.log").write_text("command: " + json.dumps(result["command"]) + "\n" + result["stdout"] + result["stderr"])


def parse_simulation(stdout, *_):
    def rows(kind):
        return [json.loads(s) for s in re.findall(rf"^{PREFIX}_{kind} (\{{.*\}})$", stdout, re.M)]
    failures = rows("FAILURE")
    summaries = rows("SUMMARY")
    observations = rows("OBSERVATION")
    timing = rows("TIMING_OBSERVATION")
    records = [int(s) for s in re.findall(rf"^{PREFIX}_CHECK_DONE (\d+)$", stdout, re.M)]
    summary = summaries[-1] if summaries else {}
    timing_counts = {rule: sum(r["check_id"] == rule for r in timing) for rule in TIMING_RULES}
    timing_complete = all(timing_counts.values()) and summary.get("timing_checks") == len(timing) if TIMING_RULES else not timing
    complete = (len(summaries) == 1 and summary.get("checks") == EXPECTED_CHECKS
                and records == list(range(1, EXPECTED_CHECKS + 1))
                and len(observations) == EXPECTED_CHECKS and timing_complete
                and f"{PREFIX}_INPUT_ERROR" not in stdout)
    status = "function_fail" if failures or summary.get("failures", 0) else "incomplete"
    if complete and summary.get("failures") == 0 and f"{PREFIX}_TEST_PASS" in stdout.splitlines():
        status = "pass"
    return dict(status=status, checks_executed=summary.get("checks", len(records)), checks_expected=EXPECTED_CHECKS,
                expected_cases=[1], completed_cases=[1] if complete else [], failures=failures,
                first_failure=failures[0] if failures else None, observations=observations,
                timing_checks_executed=len(timing), timing_rule_counts=timing_counts,
                timing_checks_enforced=bool(TIMING_RULES), timing_complete=bool(timing_complete),
                timing_failures=summary.get("timing_failures", 0))


def wave_info(path):
    if not path.is_file():
        return dict(available=False, path=None, reason="no waveform produced for this run")
    with path.open("rb") as stream:
        header = stream.read(1024 * 1024).decode("ascii", "replace")
    scale = re.search(r"\$timescale\s+([^$]+)\$end", header)
    return dict(available="$enddefinitions" in header and bool(re.search(r"(?m)^#\d+", header)),
                path=str(path), bytes=path.stat().st_size, timescale=" ".join(scale[1].split()) if scale else None)


def hex_value(value):
    try:
        return int(value, 16)
    except ValueError:
        return None


def build_trace_report(result):
    failure = result.get("first_failure")
    first = None
    if failure:
        first = dict(time=failure["time_tick"], t=failure["time_tick"], signal=failure["signal"],
            check_id=failure["check_id"], check_index=failure["check_index"], case_id=failure["case_id"],
            dut_value=hex_value(failure["actual"]), ref_value=hex_value(failure["expected"]),
            dut_literal=failure["actual"], ref_literal=failure["expected"],
            mask=int(failure["mask"], 16), tolerance=failure.get("tolerance", 0),
            dut_path="tb.observed_value_dut[63:0]", ref_path="tb.observed_value_ref[63:0]", sampling_mode="scoreboard")
    return dict(status="ok" if first else "no_failure" if result["status"] == "pass" else "unavailable",
        runtime_top_module=TOP, dut_instance="dut", time_unit="1ps", first_divergence=first,
        waveform=result["waveform"], observation_scope="tb", design_scope="tb.dut",
        sampling_event="original TB comparison at its unchanged sampling time",
        hint="The reference signal is the original TB expected value, not another RTL instance.")


def verify(args):
    if getattr(args, "verilator", None):
        raise ValueError("This official baseline requires Icarus/vvp; replace --verilator with --iverilog and --vvp. No Verilator fallback is permitted.")
    root = args.source_dir.resolve()
    output = args.output_dir.resolve() if args.output_dir else Path(tempfile.mkdtemp(prefix=TASK + "-system-"))
    if not root.is_dir() or output == root or root in output.parents:
        raise ValueError("use an existing RTL directory and an output outside the RTL tree")
    if output.exists() and any(output.iterdir()):
        raise ValueError("output must be new or empty")
    output.mkdir(parents=True, exist_ok=True)
    files = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in EXTENSIONS)
    sources = [p for p in files if p.suffix.lower() in {".v", ".sv"}]
    result = dict(status="tool_error", scope="functional", check_id=TASK + "_system", version_id=VERSION,
        runtime_top_module=TOP, source_dir=str(root), output_dir=str(output), checks_executed=0,
        checks_expected=EXPECTED_CHECKS, failures=[], first_failure=None, expected_cases=[1], completed_cases=[],
        tree_sha256=digest_files(files, root), reference_rtl_auto_added=False, golden_rtl_used=False,
        dut_modules_auto_filled=False, formal_check_run=False, suite="original", provenance=PROVENANCE,
        spec_sha256=hashlib.sha256((HERE.parent / SPEC).read_bytes()).hexdigest(),
        testset_sha256=digest_files([HERE / TB, HERE / (TASK + "_system_verify.py"), HERE / "originals/manifest.json"], HERE),
        baseline_kind="official_adapted", patch_version=PROVENANCE["patch_version"],
        official_resource_hashes=PROVENANCE["sources"], simulator_versions={},
        timing_checks_enforced=bool(TIMING_RULES), timing_checks_executed=0)
    try:
        check_resources()
        if not sources:
            raise ValueError("source directory contains no .v or .sv files")
        staged = []
        dut = output / "dut"
        for source in files:
            target = dut / source.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            if source in sources:
                staged.append(target)
        shutil.copy2(HERE / TB, output / "tb.sv")
        shutil.copytree(HERE / "originals", output / "originals")
        compiler = shutil.which(getattr(args, "iverilog", None) or default_tool("iverilog"))
        runtime = shutil.which(getattr(args, "vvp", None) or default_tool("vvp"))
        if compiler is None or runtime is None:
            raise FileNotFoundError("The official baseline requires both iverilog and vvp; no fallback or skipped checks.")
        for label, executable in [("iverilog", compiler), ("vvp", runtime)]:
            version = run_command([executable, "-V"], output, 10)
            if version["exit_code"] or version["timed_out"]:
                raise ValueError(f"Cannot query {label} version")
            result["simulator_versions"][label] = (version["stdout"] + version["stderr"]).strip().splitlines()[0]
        includes = sorted({dut, *(p.parent for p in dut.rglob("*") if p.is_file())})
        command = [compiler, "-g2012", "-gspecify", "-s", "tb", "-o", str(output / "simulation.vvp")]
        if PREFIX == "CORDIC":
            command += ["-D" + define for define in ["PIPELINE", "ROTATE", "RADIAN_16", "XY_BITS=16",
                        "THETA_BITS=16", "ITERATIONS=16", "ITERATION_BITS=4", "CORDIC_1=19896"]]
        command += ["-I" + str(path) for path in includes] + [str(output / "tb.sv"), *map(str, staged)]
        write_json(output / "source_manifest.json", dict(design_sources=[str(p.relative_to(dut)) for p in staged],
            reference_rtl_auto_added=False, compile_command=command, provenance=PROVENANCE,
            tree_sha256=result["tree_sha256"], simulator_versions=result["simulator_versions"]))
        compiled = run_command(command, output, args.compile_timeout)
        save_command(output, "compile", compiled)
        if compiled["timed_out"]:
            result.update(status="compile_timeout", error="compilation exceeded timeout")
        elif compiled["exit_code"]:
            result.update(status="compile_fail", error="see compile.log")
        else:
            sim = run_command([runtime, "-n", str(output / "simulation.vvp")], output, args.timeout)
            save_command(output, "sim", sim)
            result.update(parse_simulation(sim["stdout"]))
            result["diagnostic_excerpt"] = sim["stdout"][-6000:]
            if sim["timed_out"]:
                result.update(status="simulation_timeout", error="simulation exceeded timeout")
            elif sim["exit_code"]:
                result.update(status="simulation_runtime_fail", error="see sim.log")
    except (OSError, ValueError) as exc:
        result.update(status="tool_error", error=str(exc))
    result["waveform"] = wave_info(output / "wave.vcd")
    result["artifacts"] = {name: str(output / name) for name in ("result.json", "trace_report.json", "source_manifest.json",
        "compile.log", "sim.log", "tb.sv") if name in {"result.json", "trace_report.json"} or (output / name).is_file()}
    write_json(output / "observations.json", result.get("observations", []))
    write_json(output / "trace_report.json", build_trace_report(result))
    write_json(output / "result.json", result)
    return result


def verify_system(generated_dir):
    root, work = Path(generated_dir).resolve(), Path.cwd().resolve()
    if not root.is_dir() or work == root or root in work.parents:
        return False, "Use an existing RTL directory and a separate reviewer working directory."
    published = ("wave.vcd", "tb.sv", "result.json", "trace_report.json", "source_manifest.json", "compile.log", "sim.log",
        "compile_output.json", "sim_output.json", "vectors.json", "vectors.mem", "observations.json")
    for name in published:
        (work / name).unlink(missing_ok=True)
    runs = work / (TASK + "_runs")
    runs.mkdir(exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="run-", dir=runs))
    result = verify(argparse.Namespace(source_dir=root, output_dir=output, iverilog=default_tool("iverilog"), vvp=default_tool("vvp"),
        jobs=1, compile_timeout=210, timeout=60))
    for name in published:
        if (output / name).is_file():
            shutil.copy2(output / name, work / name)
    result["waveform"] = wave_info(work / "wave.vcd")
    result["artifacts"] = {name: str(work / name) for name in published if (work / name).is_file()}
    write_json(work / "result.json", result)
    write_json(work / "trace_report.json", build_trace_report(result))
    passed = result["status"] == "pass"
    mismatches = len(result["failures"]) if passed else max(1, len(result["failures"]))
    message = [f"{PREFIX} status: {result['status']}", f"Mismatches: {mismatches} in {result['checks_executed']} samples",
        f"Checks: {result['checks_executed']}/{EXPECTED_CHECKS}", f"Artifacts: {work}", f"Candidate snapshot: {output / 'dut'}"]
    if result.get("first_failure"):
        failure = result["first_failure"]
        message.append(f"Hint: Output '{failure['signal']}' has {mismatches} mismatches. First mismatch occurred at time {failure['time_tick']}.")
        message.append("First failure: " + json.dumps(failure))
    if result.get("error"):
        message.append("Error: " + result["error"])
        log = output / ("compile.log" if result["status"].startswith("compile") else "sim.log")
        if log.is_file():
            message.append(log.read_text(errors="replace")[-6000:])
    return passed, "\n".join(message)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_dir", type=Path, nargs="?")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--iverilog", default=default_tool("iverilog"))
    parser.add_argument("--vvp", default=default_tool("vvp"))
    parser.add_argument("--verilator", help="Removed backend: use --iverilog/--vvp; never silently falls back.")
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--compile-timeout", type=float, default=210)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--list-cases", action="store_true")
    parser.add_argument("--case", type=int, choices=[0, 1], default=0, help="0 or 1 runs the original TB.")
    args = parser.parse_args(argv)
    if args.list_cases:
        print(json.dumps(CASES, indent=2)); return 0
    if args.verilator:
        parser.error("--verilator is not supported by the restored official baseline; use --iverilog and --vvp")
    if not args.source_dir or not args.source_dir.is_dir():
        parser.error("provide the complete DUT source directory")
    if args.jobs <= 0 or any(not math.isfinite(t) or t <= 0 for t in [args.timeout, args.compile_timeout]):
        parser.error("job count and timeouts must be positive and finite")
    try:
        result = verify(args)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["status"] == "pass" else 2 if result["status"] in {"tool_error", "incomplete"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
