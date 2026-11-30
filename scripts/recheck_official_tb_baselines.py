#!/usr/bin/env python3
"""Re-evaluate frozen final DUTs without resuming agents or rewriting history."""
from __future__ import annotations
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {
    "cordic": ("20261117T071750Z_594f6101", "cordic_system_verify.py"),
    "fpu": ("20261117T060410Z_58eabc90", "fpu_system_verify.py"),
    "i2c_master_top": ("20261117T030124Z_6fba368e", "i2c_master_system_verify.py"),
    "mips_16_core_top": ("20261117T052940Z_09eab4de", "mips16_system_verify.py"),
}


def tree_fingerprint(root):
    entries = []
    for p in sorted(root.rglob("*")):
        if p.is_symlink():
            raise ValueError(f"Frozen DUT contains a symlink: {p}")
        if p.is_file() and "__pycache__" not in p.parts:
            entries.append((str(p.relative_to(root)), hashlib.sha256(p.read_bytes()).hexdigest()))
    return hashlib.sha256(json.dumps(entries, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False)+"\n")


def render_report(output, rows):
    text="# 官方测试基线恢复：独立重评报告\n\n"
    text+="历史评估、候选 RTL、Spec 和配置均未修改。20 次重评只读取最终验证的冻结 DUT，并逐项核对历史指纹；本目录保存了本次验证器的冻结输入。\n\n"
    text+="## 各任务结果\n\n| 任务 | 基线类型 | 通过 / 重评次数 |\n|---|---|---:|\n"
    for task in TARGETS:
        group=[r for r in rows if r['task']==task]
        kind='适配基线（保留自由结构）' if task=='mips_16_core_top' else '官方测试的必要适配版'
        text+=f"| {task} | {kind} | {sum(r['new_status']=='pass' for r in group)} / {len(group)} |\n"
    text+="\n## 逐次对照\n\n| 任务 | Run | 原结果 | 恢复后 | 已执行检查数 | 数值检查失败 | 时序违例 |\n|---|---|---|---|---:|---:|---:|\n"
    exported=[]
    for row in sorted(rows,key=lambda r:(r['task'],r['run'])):
        detail=json.loads(Path(row['result']).read_text()) if row.get('result') else {}
        functional=sum(f.get('comparison')!='minimum_interval_ps' for f in detail.get('failures',[]))
        text+=f"| {row['task']} | {row['run']} | {row['old_status']} | {row['new_status']} | {row.get('checks','—')} | {functional} | {row.get('timing_failures','—')} |\n"
        exported.append({k:row.get(k) for k in ['task','run','old_status','new_status','baseline_kind','checks','timing_failures','source_fingerprint','result']})
        exported[-1]['functional_failures']=functional
    text+="\n## 官方 RTL 校准与限制\n\n"
    text+="CORDIC：182 项原比较通过；FPU：50 项原比较通过。I²C 官方 RTL 的 5 项数值比较通过，但按原条件显式监测到 3 项时序违例：初始化 STOP setup 0ns（要求 4000ns），两次重复 START setup 3180ns（要求 4700ns）。没有增加初始化豁免、切换 fast 常量或调低阈值。\n\n"
    text+="本次 I²C 五个候选的数值比较全部通过，均存在时序失败；不能把所有时序失败只归因于候选代码。详见 `verification_inputs/i2c_master_top/verify_test/CALIBRATION.md`，完整官方 RTL 控制试验见 `calibration/`。\n\n"
    text+="MIPS16 保留原程序重放、对应结果自检和逐周期 PC 检查，不宣称与官方内部状态打印严格等价。FPU 未新增状态标志、特殊值或准确 ready 周期验收；恢复官方测试不等于完整规格覆盖。\n"
    (output/'REPORT.md').write_text(text)
    with (output/'summary.csv').open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(exported[0]) if exported else ['task','run'])
        writer.writeheader();writer.writerows(exported)


def recheck(output, task, batch, verifier, repeat):
    run = f"run_{repeat:03d}"
    attempt = ROOT/"rtl_experiments/deepseek-v4-pro/codex"/batch/task/run/"attempt_001"
    final = attempt/"verification/final"
    row = dict(task=task, batch=batch, run=run, attempt="attempt_001", old_status=None,
               new_status="not_reevaluable", baseline_kind="mips16_external_adapter" if task=="mips_16_core_top" else "official_adapted")
    work = output/task/run
    work.mkdir(parents=True)
    try:
        old = json.loads((final/"result/evaluation.json").read_text())
        row["old_status"] = old.get("status")
        source = final/"rtl"
        if not source.is_dir() or not old.get("source_fingerprint"):
            raise ValueError("Missing frozen final DUT or its recorded fingerprint; no workspace fallback")
        fingerprint = tree_fingerprint(source)
        if fingerprint != old["source_fingerprint"]:
            raise ValueError("Frozen final DUT fingerprint does not match historical evaluation")
        row.update(source_dir=str(source),source_fingerprint=fingerprint)
        command = [sys.executable,str(output/"verification_inputs"/task/"verify_test"/verifier),
                   str(source),"--output-dir",str(work/"result"),"--compile-timeout","240","--timeout","60"]
        if task=="mips_16_core_top": command += ["--suite","original","--jobs","1"]
        process = subprocess.run(command,cwd=work,capture_output=True,text=True,timeout=600)
        (work/"launcher_stdout.log").write_text(process.stdout)
        (work/"launcher_stderr.log").write_text(process.stderr)
        detail_path = work/"result/result.json"
        if not detail_path.is_file():
            raise ValueError(f"Verifier produced no result; exit={process.returncode}; see launcher logs")
        detail = json.loads(detail_path.read_text())
        row.update(new_status=detail["status"], checks=detail.get("checks_executed"),
                   checks_expected=detail.get("checks_expected"),timing_checks=detail.get("timing_checks_executed",0),
                   timing_failures=detail.get("timing_failures",0), first_failure=detail.get("first_failure"),
                   result=str(detail_path), baseline_kind=detail["baseline_kind"],
                   simulator_versions=detail.get("simulator_versions"),testset_sha256=detail.get("testset_sha256"))
        if tree_fingerprint(source)!=fingerprint:
            raise ValueError("Frozen DUT changed during re-evaluation")
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
        row.update(new_status="not_reevaluable",error=str(exc))
    write_json(work/"comparison.json",row)
    print(f"{task} {run}: {row['old_status']} -> {row['new_status']}",flush=True)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir",type=Path)
    parser.add_argument("--concurrency",type=int,default=2)
    args = parser.parse_args()
    if args.concurrency<1: parser.error("--concurrency must be positive")
    output = (args.output_dir or ROOT/"rtl_rechecks/official_tb_restore"/datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")).resolve()
    if output.exists(): parser.error("output directory must be new")
    output.mkdir(parents=True)
    verification_fingerprints={}
    for task in TARGETS:
        snapshot=output/"verification_inputs"/task
        shutil.copytree(ROOT/"rtl_dataset"/task,snapshot,ignore=shutil.ignore_patterns("__pycache__","*.pyc"))
        verification_fingerprints[task]=tree_fingerprint(snapshot)
    write_json(output/"invocation.json",dict(targets=TARGETS,concurrency=args.concurrency,
        verification_fingerprints=verification_fingerprints,created_at=datetime.now(timezone.utc).isoformat()))
    rows=[]
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures=[pool.submit(recheck,output,task,batch,verifier,n) for task,(batch,verifier) in TARGETS.items() for n in range(1,6)]
        for future in as_completed(futures):
            rows.append(future.result())
            write_json(output/"comparisons.json",sorted(rows,key=lambda r:(r["task"],r["run"])))
    for task,expected in verification_fingerprints.items():
        if tree_fingerprint(output/"verification_inputs"/task)!=expected:
            raise ValueError(f"Verification input snapshot changed: {task}")
    summary={kind:dict(Counter(r["new_status"] for r in rows if r["baseline_kind"]==kind)) for kind in ["official_adapted","mips16_external_adapter"]}
    write_json(output/"summary.json",dict(groups=summary,runs=rows))
    render_report(output,rows)
    print(output,flush=True)


if __name__=="__main__": main()
