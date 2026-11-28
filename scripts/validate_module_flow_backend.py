#!/usr/bin/env python3
"""Original RTL + zero-output injection against unchanged TBs, without a model."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zerorepo.config.paths import realbench_root, verilator_bin
from zerorepo.experiments.common import ROOT, atomic_json, tree_fingerprint
from zerorepo.experiments.realbench import discover, snapshot, simulate
from zerorepo.rtl_impl.module_planner.utils.module_flow import ports, canonical_frame, VERSION


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=realbench_root())
    parser.add_argument("--toolchain-bin", default=verilator_bin())
    parser.add_argument("--tasks", nargs="+", default=["sd_crc_7", "aes_key_expand_128", "e203_exu_alu_rglr"])
    parser.add_argument("--output", type=Path, default=ROOT / "docs/module-flow-backend-validation.json")
    args = parser.parse_args()
    tasks = discover(args.dataset)
    directory = Path(tempfile.mkdtemp(prefix="module-flow-backend-"))
    report = {"flow_version": VERSION, "checked_at": datetime.now(timezone.utc).isoformat(),
              "artifact_directory": str(directory), "tasks": {}}
    for name in args.tasks:
        started = time.monotonic()
        public, oracle = directory / name / "input", directory / name / "oracle"
        desc = {**tasks[name], **snapshot(tasks[name], public, oracle), "snapshot": str(public),
                "input_fingerprint": tree_fingerprint(public), "toolchain_bin": args.toolchain_bin}
        original = simulate(desc, None, directory / name / "original")
        context = __import__("json").loads((public / "task_context.json").read_text())
        frame = canonical_frame(context["target_interface"])
        candidate = directory / name / "wrong_rtl";candidate.mkdir()
        includes = "".join(f'`include "{p.name}"\n' for p in public.glob("*.v*"))
        frame = re.sub(r"\boutput\s+reg\b", "output wire", frame)
        assignments = "\n".join(f"assign {p.name} = 0;" for p in ports(frame) if p.direction == "output")
        code = frame.rsplit("endmodule", 1)[0] + assignments + "\nendmodule\n"
        (candidate / (name + ".v")).write_text(includes + code)
        for header in public.glob("*.v*"):
            (candidate / header.name).write_bytes(header.read_bytes())
        wrong = simulate({**desc, "calibration": original}, candidate, directory / name / "wrong")
        report["tasks"][name] = {"original": original, "wrong": wrong,
            "seconds": round(time.monotonic() - started, 2),
            "accepted": original["status"] == "pass" and wrong.get("failure_kind") == "function"}
        atomic_json(args.output, report)
        print(name, "original=" + original["status"], "injected=" + wrong["status"],
              "kind=" + str(wrong.get("failure_kind")), flush=True)
    return 0 if all(r["accepted"] for r in report["tasks"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
