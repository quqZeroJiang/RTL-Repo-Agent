#!/usr/bin/env python3
"""Check all RealBench module boundaries/resources; no build or model requests."""
import argparse
import hashlib
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zerorepo.config.paths import realbench_root
from zerorepo.experiments.common import ROOT, atomic_json, digest
from zerorepo.experiments.realbench import discover, inspect, interfaces, oracle_files
from zerorepo.rtl_impl.module_planner.utils.module_flow import ports, canonical_frame, VERSION
from zerorepo.rtl_impl.port_contracts import ansi_module_ports, interface_contract_errors


def check(task):
    report = {"family": task["family"], "errors": inspect(task)["errors"]}
    if report["errors"]:
        return report
    oracle = Path(task["directory"]) / "verification"
    try:
        frame = interfaces((oracle / (task["name"] + "_top.sv")).read_text())[task["name"]]
        report["port_count"] = len(ports(frame))
        report["interface_fingerprint"] = digest([vars(p) for p in ports(frame)])
        report["errors"].extend(interface_contract_errors(
            ansi_module_ports(frame), ports(frame), label=f"{task['name']} generation interface"))
        if ports(canonical_frame(frame)) != ports(frame):
            raise ValueError("Canonical interface changes ports")
        deps = {}
        for path in oracle_files(oracle):
            if path.suffix in {".v", ".sv"} and not path.name.endswith(("_ref.sv", "_top.sv", "_testbench.sv", "_stimulus_gen.sv")):
                for name, declaration in interfaces(path.read_text()).items():
                    parsed = [vars(p) for p in ports(declaration)]
                    report["errors"].extend(interface_contract_errors(
                        ansi_module_ports(declaration), ports(declaration), label=f"{name} dependency interface"))
                    deps[name] = {"port_count": len(parsed), "interface_fingerprint": digest(parsed)}
        report["dependencies"] = deps
        report["verification_fingerprint"] = digest({p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                                     for p in oracle_files(oracle)})
    except (OSError, ValueError, KeyError, IndexError) as exc:
        report["errors"].append(str(exc))
    return {**report, "status": "blocked" if report["errors"] else "ready"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=realbench_root())
    parser.add_argument("--output", type=Path, default=ROOT / "docs/module-flow-resource-audit.json")
    args = parser.parse_args()
    rows = {name: check(task) for name, task in discover(args.dataset).items()}
    result = {"flow_version": VERSION, "checked_at": datetime.now(timezone.utc).isoformat(),
              "total": len(rows), "ready": sum(not r["errors"] for r in rows.values()), "tasks": rows}
    atomic_json(args.output, result)
    print(f"RealBench module resources: {result['ready']}/{result['total']} ready; {args.output}")
    for name, row in rows.items():
        if row["errors"]:
            print(name, "; ".join(row["errors"]))
    return 0 if result["ready"] == result["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
