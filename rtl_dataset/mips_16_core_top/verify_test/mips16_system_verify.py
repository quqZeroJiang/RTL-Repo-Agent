#!/usr/bin/env python3
"""MIPS16 program results and five-stage execution timing through top-level PC.

Compare PC on every clock against an independent instruction-level pipeline
schedule. Do not access DUT internal ports, instances, arrays or register buses.
The DUT loads program.hex as its memory initialization input. No RTL is supplied.
Default: original test1/test2 images plus software checks of their results.
The previous supplemental suite is available explicitly with --suite extended.
Exit codes: 0 pass, 1 DUT failure, 2 tool/configuration/incomplete error.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import signal
import subprocess
import tempfile
import time

HERE=Path(__file__).resolve().parent
VERSION="mips16-five-stage-external-timing-v4"
PROVENANCE=json.loads((HERE/"originals/manifest.json").read_text())
EXTENSIONS={".v",".sv",".vh",".svh",".inc"}
EXTENDED_CASES={1:"reset_and_zero_register",2:"arithmetic",3:"logic",4:"full_width_shifts",
       5:"memory_and_address_alias",6:"raw_dependencies",7:"branch_delay_and_loops",
       8:"pc_wrap",9:"original_programs",10:"seeded_execution"}
CASES={1:"original_test1_fetch",2:"original_test2_fetch",
       3:"original_test1_functional_results",4:"original_test2_functional_results"}
def write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")

def digest_files(paths: list[Path], base: Path) -> str:
    digest = hashlib.sha256()
    for path in paths:
        digest.update(str(path.relative_to(base)).encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()

def run_command(command: list[str], cwd: Path, timeout: float) -> dict:
    env = os.environ.copy()
    env["PATH"] = str(Path(command[0]).resolve().parent) + os.pathsep + env.get("PATH", "")
    with subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, errors="replace",
                          start_new_session=True) as process:
        timed_out = False
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate()
    return dict(command=command, exit_code=process.returncode, timed_out=timed_out,
                stdout=stdout, stderr=stderr)

def save_command(output_dir: Path, name: str, result: dict) -> None:
    write_json(output_dir / f"{name}_output.json", result)
    (output_dir / f"{name}.log").write_text(
        "command: " + json.dumps(result["command"]) + "\n" +
        result["stdout"] + "\n" + result["stderr"]
    )

def wave_info(path: Path) -> dict:
    if not path.is_file():
        return dict(available=False, path=None, reason="no waveform produced for this run")
    with path.open("rb") as stream:
        header = stream.read(1024 * 1024).decode("ascii", errors="replace")
    scale = re.search(r"\$timescale\s+([^$]+)\$end", header)
    available = "$enddefinitions" in header and bool(re.search(r"(?m)^#\d+", header))
    return dict(available=available, path=str(path), bytes=path.stat().st_size,
                timescale=" ".join(scale.group(1).split()) if scale else None)

def default_verilator() -> str:
    installed = shutil.which("verilator")
    if installed:
        return installed
    conda = Path.home() / "miniconda3/envs/realbench/bin/verilator"
    return str(conda) if conda.is_file() else "verilator"

LEGACY_PROGRAMS=(('original_test1', (37384, 37960, 38536, 6296, 47170, 43586, 11560, 49592, 40897, 0, 0, 0, 0, 0, 0, 0, 0), 150), ('original_test2', (37404, 37905, 39937, 40448, 39440, 40897, 14736, 49410, 0, 5832, 25200, 33968, 10616, 49411, 0, 49205, 0, 49215, 0), 300))


def sext6(value: int) -> int:
    return ((value & 63) ^ 32)-32


def alu(op: int, a: int, b: int) -> int:
    if op in (1,9,10,11): value=a+b
    elif op==2: value=a-b
    elif op==3: value=a&b
    elif op==4: value=a|b
    elif op==5: value=a^b
    elif op==6: value=(a<<b) if b<16 else 0
    elif op==7: value=(((0xffff0000 if a&0x8000 else 0)|a)>>b) if b<32 else 0
    elif op==8: value=(a>>b) if b<32 else 0
    else: value=0
    return value&65535


def interpret(words: list[int], steps: int) -> tuple[list[int],list[int]]:
    regs=[0]*8; memory={}; pc=0; pending=None; trace=[0]
    for _ in range(steps):
        word=words[pc];op=word>>12;rd=(word>>9)&7;rs=(word>>6)&7;rt=(word>>3)&7
        a=regs[rs];b=regs[rt];imm=sext6(word)
        next_target=None
        if 1<=op<=9:
            if rd: regs[rd]=alu(op,a,imm if op==9 else b)
        elif op in (10,11):
            address=(a+imm)&255
            if op==11: memory[address]=regs[rd]
            else:
                if address not in memory: raise ValueError(f"program reads uninitialized data address {address}")
                if rd: regs[rd]=memory[address]
        elif op==12:
            if pending is not None: raise ValueError("branch in delay slot")
            if rd!=0: raise ValueError("unsupported branch condition")
            if a==0: next_target=(pc+1+imm)&255
        elif op!=0: raise ValueError(f"unsupported opcode {op}")
        pc=(pc+1)&255 if pending is None else pending
        pending=next_target;trace.append(pc)
    return trace,regs


def pipeline_schedule(words: list[int], transitions: int, memory: dict[int, int]) -> list[int]:
    """Five overlapping instruction ages, register-file reads and no bypass.

    Tokens carry instruction semantics, not RTL control encodings/bus layouts.
    All edge decisions read the old state; write-back becomes visible to decode
    on the next edge. Storage survives a reset between epochs via ``memory``.
    """
    regs=[0]*8;pc=0;decoded=0;execute=None;access=None;writeback=None
    schedule=[];changed=0
    while changed<transitions:
        if len(schedule)>=33*transitions:
            raise ValueError("pipeline reference made no forward progress")
        op=decoded>>12;rd=(decoded>>9)&7;src1=(decoded>>6)&7
        src2=0 if op in (0,9,10,12) else rd if op==11 else (decoded>>3)&7
        destinations={token["tag"] for token in (execute,access,writeback) if token}
        stalled=any(source and source in destinations for source in (src1,src2))
        a=regs[src1];b=regs[(decoded>>3)&7];imm=sext6(decoded)
        issued=None
        if not stalled:
            issued=dict(tag=rd,write=1<=op<=10,result=0,load=op==10,
                        store=op==11,address=(a+imm)&255,data=regs[rd])
            if 1<=op<=9:issued["result"]=alu(op,a,imm if op==9 else b)
        next_writeback=dict(access) if access else None
        if next_writeback and next_writeback["load"]:
            next_writeback["result"]=memory.get(next_writeback["address"],0)
        next_pc=pc if stalled else (pc+(imm if op==12 and rd==0 and a==0 else 1))&255
        next_decoded=decoded if stalled else words[pc]
        if writeback and writeback["write"] and writeback["tag"]:
            regs[writeback["tag"]]=writeback["result"]
        if access and access["store"]:memory[access["address"]]=access["data"]
        writeback,access,execute=next_writeback,execute,issued
        decoded=next_decoded
        changed+=next_pc!=pc;pc=next_pc;schedule.append(pc)
    return schedule


def cycle_epochs(program: dict) -> list[list[int]]:
    memory={};epochs=[]
    lengths=([program["reset_at"]] if program["reset_at"] else [])+[len(program["trace"])]
    for length in lengths:
        schedule=pipeline_schedule(program["words"],length-1,memory)
        path=[0]
        for pc in schedule:
            if pc!=path[-1]:path.append(pc)
        if path!=program["trace"][:length]:
            raise ValueError(f"pipeline schedule disagrees with ISA trace: {program['name']}")
        epochs.append(schedule)
    return epochs


class Program:
    def __init__(self):
        self.words=[];self.labels={};self.fixups=[]

    def emit(self,op,rd=0,a=0,b=0,imm=0):
        self.words.append((op<<12)|(rd<<9)|(a<<6)|((imm&63) if op>=9 else (b<<3)))

    def label(self,name): self.labels[name]=len(self.words)

    def branch(self,reg,label):
        self.fixups.append((len(self.words),reg,label));self.emit(12,a=reg)

    def constant(self,reg,value):
        value&=65535
        signed=value if value<32768 else value-65536
        if -32<=signed<=31: self.emit(9,reg,imm=signed);return
        self.emit(9,6,imm=4)
        digits=[(value>>shift)&15 for shift in (12,8,4,0)]
        self.emit(9,reg,imm=digits[0])
        for digit in digits[1:]:
            self.emit(6,reg,reg,6)
            self.emit(9,reg,reg,imm=digit)

    def equal(self,reg,value):
        self.constant(5,value)
        self.emit(2,4,reg,5)
        ok=f"ok_{len(self.words)}";bad=f"bad_{len(self.words)}"
        self.branch(4,ok);self.emit(0)
        self.label(bad);self.branch(0,bad);self.emit(0)
        self.label(ok)

    def finish(self):
        self.label("done");self.branch(0,"done");self.emit(0)
        return self.image()

    def image(self):
        if len(self.words)>256: raise ValueError("program exceeds instruction memory")
        words=self.words.copy()
        for location,reg,label in self.fixups:
            offset=self.labels[label]-location-1
            if not -32<=offset<=31: raise ValueError("branch out of range")
            words[location]=(12<<12)|(reg<<6)|(offset&63)
        return words+[0]*(256-len(words))


def generate_extended(seed: int=1,selected_case: int=0) -> list[dict]:
    rng=random.Random(seed);programs=[]

    def add(group,name,p,steps=None,reset_at=0):
        if selected_case and selected_case!=group:return
        words=p.finish() if isinstance(p,Program) else p
        length=(len(p.words)*3+80) if steps is None and isinstance(p,Program) else steps
        trace,regs=interpret(words,length)
        if any(a==b for a,b in zip(trace,trace[1:])):raise ValueError("ambiguous adjacent identical fetch addresses")
        programs.append(dict(case_id=len(programs)+1,group=group,name=name,words=words,trace=trace,
                             final_registers=regs,reset_at=reset_at))

    p=Program()
    for reg in range(1,8):
        ok=f"zero_{reg}";bad=f"nonzero_{reg}"
        p.branch(reg,ok);p.emit(0);p.label(bad);p.branch(0,bad);p.emit(0);p.label(ok)
    p.emit(9,0,imm=31);p.emit(9,1,imm=1);p.equal(1,1)
    add(1,"reset_registers_and_r0",p,reset_at=17)
    for op,a,b in [(1,32767,1),(2,0,1),(1,65535,1),(9,65535,-32),(9,32767,31)]:
        p=Program();p.constant(1,a)
        if op==9:p.emit(op,3,1,imm=b)
        else:p.constant(2,b);p.emit(op,3,1,2)
        p.equal(3,alu(op,a,b));add(2,f"arithmetic_{op}_{a}_{b}",p)
    for op in [3,4,5]:
        a,b=0xa55a,0x3cc3;p=Program();p.constant(1,a);p.constant(2,b);p.emit(op,3,1,2)
        p.equal(3,alu(op,a,b));add(3,f"logic_{op}",p)
    for op in [6,7,8]:
        for count in [0,1,15,16,17,31,32,65535]:
            p=Program();a=65533;p.constant(1,a);p.constant(2,count);p.emit(op,3,1,2)
            p.equal(3,alu(op,a,count));add(4,f"shift_{op}_{count}",p)
    for base,offset,alias in [(0,-1,256),(255,1,-1),(511,-32,255)]:
        value=rng.randrange(65536);p=Program();p.constant(1,base);p.constant(2,value)
        p.emit(11,2,1,imm=offset);p.emit(10,3,1,imm=offset)
        p.equal(3,value)
        # The same low eight address bits must address the same word.
        p.constant(1,alias);alias_offset=((base+offset-alias+128)&255)-128
        if -32<=alias_offset<=31:
            p.emit(10,3,1,imm=alias_offset);p.equal(3,value)
        add(5,f"memory_{base}_{offset}",p,reset_at=23)
    for spacing in range(4):
        p=Program();p.emit(9,1,imm=7)
        for _ in range(spacing):p.emit(0)
        p.emit(9,2,1,imm=9);p.emit(1,3,1,2);p.emit(9,1,3,imm=-1)
        p.equal(1,22);p.equal(3,23);add(6,f"dependency_spacing_{spacing}",p)
    for zero in [True,False]:
        p=Program();p.emit(9,1,imm=0 if zero else 3)
        p.branch(1,"target");p.emit(9,2,2,imm=1)
        p.emit(9,2,2,imm=7);p.emit(0);p.label("target")
        p.equal(2,1 if zero else 8);add(7,f"branch_{zero}_delay_slot",p)
    p=Program();p.emit(9,1,imm=5);p.label("loop");p.emit(9,1,1,imm=-1)
    p.branch(1,"exit");p.emit(9,2,2,imm=1)
    p.branch(0,"loop");p.emit(0);p.label("exit");p.equal(2,5)
    add(7,"backward_branch_loop",p)
    add(8,"pc_modulo_256",[0]*256,steps=296,reset_at=90)
    # Original test programs are embedded below; no external fixtures are loaded.
    for name,words,steps in LEGACY_PROGRAMS:
        add(9,name,list(words)+[0]*(256-len(words)),steps=steps,reset_at=33)
    for trial in range(8):
        p=Program();regs=[0]*8
        for reg in [1,2,3]:
            value=rng.randrange(-32,32);p.constant(reg,value);regs[reg]=value&65535
        for _ in range(12):
            op=rng.randrange(1,10);rd=rng.randrange(1,4);a=rng.randrange(4);b=rng.randrange(4)
            if op==9:
                imm=rng.randrange(-32,32);p.emit(op,rd,a,imm=imm);value=alu(op,regs[a],imm)
            else:p.emit(op,rd,a,b);value=alu(op,regs[a],regs[b])
            regs[rd]=value
        for reg in [1,2,3]:p.equal(reg,regs[reg])
        add(10,f"seeded_{trial}",p,reset_at=19 if trial==0 else 0)
    return programs


def generate(seed: int=1, selected_case: int=0, suite: str="original") -> list[dict]:
    """Original program images plus architectural result checks in software.

    Unmodified images preserve both original tests. Separate derivatives append
    checking instructions to inspect results through branch outcomes on pc.
    Cycle-by-cycle PC checks cover dependency and branch timing without requiring
    a particular module partition, instance name or internal interface.
    """
    if suite == "extended":
        return generate_extended(seed, selected_case)
    programs=[]

    def add(group, name, words, steps, provenance):
        if selected_case not in (0,group): return
        trace,regs=interpret(words,steps)
        if any(a==b for a,b in zip(trace,trace[1:])):
            raise ValueError("ambiguous adjacent identical fetch addresses")
        programs.append(dict(case_id=len(programs)+1,group=group,name=name,words=words,trace=trace,
            final_registers=regs,reset_at=0,provenance=provenance))

    for i,(name,words,steps) in enumerate(LEGACY_PROGRAMS,1):
        add(i,name,list(words)+[0]*(256-len(words)),steps,
            f"Des/mips_16/mips_16_core_top/test{i}.prog; original image unchanged, zero-filled to 256 words")

    def assert_zero(p,reg):
        ok=f"ok_{len(p.words)}";bad=f"bad_{len(p.words)}"
        p.branch(reg,ok);p.emit(0)
        p.label(bad);p.branch(0,bad);p.emit(0)
        p.label(ok)

    def assert_register(p,reg,value,scratch):
        # ADDI immediates are signed six-bit values. Subtract the constant
        # in pieces without requiring any other register to hold a constant.
        remaining=-value; source=reg
        while remaining:
            delta=max(-32,min(31,remaining))
            p.emit(9,scratch,source,imm=delta)
            remaining-=delta;source=scratch
        assert_zero(p,scratch if value else reg)

    p=Program();p.words=list(LEGACY_PROGRAMS[0][1][:7])
    # Original test1 computes R1=8,R2=16,R3=24,R4=40,R5=40,R6=0,
    # stores 40 at memory[10], and loads it back. Its branch-to-start and
    # delay-slot counter are exercised separately by the unchanged image.
    assert_zero(p,7)
    for reg,value in [(1,8),(2,16),(3,24),(4,40),(5,40),(6,0)]:
        assert_register(p,reg,value,7)
    p.emit(10,7,1,imm=2);assert_register(p,7,40,7)
    add(3,"original_test1_result_checks",p.finish(),220,
        "original test1 first seven instructions retained; software checks replace internal register/RAM printing")

    p=Program();p.words=list(LEGACY_PROGRAMS[1][1][:17])
    # Original test2 is the shift/add multiplication 28*17=476.
    # Replace only its terminal stop loop with the checking epilogue.
    for reg in [1,2,4]: assert_zero(p,reg)
    for reg,value in [(3,476),(5,16),(6,1),(7,16)]:
        assert_register(p,reg,value,4)
    add(4,"original_test2_result_checks",p.finish(),460,
        "original test2 executable body retained; terminal loop replaced by software checks including R3=476")
    return programs


def disassemble(words: list[int]) -> str:
    names=("NOP","ADD","SUB","AND","OR","XOR","SL","SR","SRU","ADDI","LD","ST","BZ")
    lines=[]
    for address,w in enumerate(words):
        op=w>>12;rd=(w>>9)&7;rs=(w>>6)&7;rt=(w>>3)&7
        if op==0:instruction="NOP"
        elif op<9:instruction=f"{names[op]} R{rd},R{rs},R{rt}"
        elif op<12:instruction=f"{names[op]} R{rd},R{rs},{sext6(w)}"
        elif op==12:instruction=f"BZ R{rs},{sext6(w)} ; target={(address+1+sext6(w))&255:02x}"
        else:instruction=f".word 0x{w:04x}"
        lines.append(f"{address:02x}: {w:04x}  {instruction}")
    return "\n".join(lines)+"\n"


def parse_simulation(stdout: str, program: dict) -> dict:
    failures=[json.loads(s) for s in re.findall(r"^MIPS16_FAILURE (\{.*\})$",stdout,re.M)]
    summaries=re.findall(r"^MIPS16_SUMMARY (\{.*\})$",stdout,re.M)
    records=[tuple(map(int,m)) for m in re.findall(r"^MIPS16_EPOCH_DONE (\d+) (\d+) (\d+)$",stdout,re.M)]
    lengths=([program["reset_at"]] if program["reset_at"] else [])+[len(program["trace"])]
    expected=[(program["case_id"],i,n-1) for i,n in enumerate(lengths,1)]
    summary=json.loads(summaries[-1]) if summaries else {};status="incomplete"
    transitions=sum(n-1 for n in lengths);cycles=summary.get("cycles",-1)
    expected_cycles=sum(map(len,program.get("cycle_epochs") or cycle_epochs(program)))
    if failures or summary.get("failures",0):status="function_fail"
    elif (len(summaries)==1 and records==expected and summary.get("failures")==0 and
          summary.get("transitions_done")==transitions and summary.get("epochs")==len(lengths) and
          summary.get("reset_checks")==4*len(lengths) and cycles==expected_cycles and
          summary.get("pipeline_cycles")==cycles and
          summary.get("pipeline_checks")==cycles and
          summary.get("checks")==4*len(lengths)+2*cycles and
          "MIPS16_TEST_PASS" in stdout.splitlines() and "MIPS16_INPUT_ERROR" not in stdout):status="pass"
    for f in failures:
        i=f.get("trace_index",0)
        f.update(program_name=program["name"],program_group=program["group"])
        if i>0:f["previous_expected_pc"]=program["trace"][i-1]
    return dict(status=status,checks_executed=summary.get("checks",0),cycles=max(0,cycles),
        pipeline_checks=summary.get("pipeline_checks",0),pipeline_cycles=summary.get("pipeline_cycles",0),
        failures=failures,first_failure=failures[0] if failures else None,transitions_completed=summary.get("transitions_done",0))


def build_trace_report(result: dict) -> dict:
    f=result.get("first_failure");first=None
    if f:
        first=dict(time=f["time_tick"],t=f["time_tick"],signal=f["signal"],check_id=f["check_id"],
            case_id=f["case_id"],epoch=f["epoch"],trace_index=f["trace_index"],
            dut_value=int(f["actual"],16),ref_value=int(f["expected"],16),mask=int(f["mask"],16),
            dut_value_hex=f["actual"],ref_value_hex=f["expected"],
            dut_path="tb.observed_value_dut[63:0]",ref_path="tb.observed_value_ref[63:0]",sampling_mode="scoreboard")
    return dict(status="ok" if first else "no_failure" if result["status"]=="pass" else "unavailable",
        runtime_top_module="mips_16_core_top",dut_instance="dut",time_unit="1ps",first_divergence=first,
        waveform=result["waveform"],observation_scope="tb",design_scope="tb.dut",
        sampling_event="top-level PC at every rising edge and between edges",
        hint="Inspect program.hex, program.json, trace.mem and cycle_trace.mem; no DUT hierarchy is prescribed.")


def verify(args: argparse.Namespace) -> dict:
    root=args.source_dir.resolve()
    output=args.output_dir.resolve() if args.output_dir else Path(tempfile.mkdtemp(prefix="mips16-system-"))
    output.mkdir(parents=True,exist_ok=True)
    files=sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in EXTENSIONS)
    sources=[p for p in files if p.suffix.lower() in {".v",".sv"}]
    suite=getattr(args,"suite","original")
    programs=generate(args.seed,args.case,suite)
    result=dict(status="tool_error",scope="external_pc_cycle_timing_and_functional",check_id="mips16_system",version_id=VERSION,
        runtime_top_module="mips_16_core_top",seed=args.seed,selected_case=args.case,suite=suite,source_dir=str(root),
        output_dir=str(output),tree_sha256=digest_files(files,root),checks_executed=0,failures=[],first_failure=None,
        reference_rtl_auto_added=False,formal_check_run=False,pipeline_checks=0,pipeline_cycles=0,
        baseline_kind="mips16_external_adapter",patch_version=PROVENANCE["patch_version"],
        official_resource_hashes=PROVENANCE["sources"],simulator_versions={},
        original_tb_equivalent=False,
        programs_expected=len(programs),programs_completed=0,
        expected_cases=sorted({p["group"] for p in programs}),completed_cases=[],program_results=[],
        spec_sha256=hashlib.sha256((HERE.parent/"mips16_system.md").read_bytes()).hexdigest(),
        testset_sha256=digest_files([HERE/"mips16_system_verify.py",HERE/"mips16_testbench.sv"],HERE))
    try:
        for relative,expected in PROVENANCE["resources"].items():
            if hashlib.sha256((HERE/relative).read_bytes()).hexdigest()!=expected:
                raise ValueError(f"Verification resource differs from manifest: {relative}")
        if not sources:raise ValueError("source directory contains no .v or .sv files")
        for program in programs:program["cycle_epochs"]=cycle_epochs(program)
        dut=output/"dut";staged=[]
        for source in files:
            target=dut/source.relative_to(root);target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,target)
            if source in sources:staged.append(target)
        shutil.copy2(HERE/"mips16_testbench.sv",output/"tb.sv")
        write_json(output/"programs.json",programs)
        executable=shutil.which(args.verilator)
        if executable is None:raise FileNotFoundError(f"Verilator not found: {args.verilator}")
        version=run_command([executable,"--version"],output,10)
        if version["exit_code"] or version["timed_out"]:raise ValueError("Cannot query Verilator version")
        result["simulator_versions"]["verilator"]=(version["stdout"]+version["stderr"]).strip().splitlines()[0]
        includes=sorted({dut,*(p.parent for p in dut.rglob("*") if p.is_file())})
        command=[executable,"--binary","--timing","--trace","--assert","--top-module","tb",
            "--Mdir",str(output/"obj_dir"),"-o","mips16_sim","-j",str(args.jobs),"-CFLAGS","-O0","-Wno-fatal"]
        command += ["-I"+str(p) for p in includes]+[str(output/"tb.sv"),*map(str,staged)]
        write_json(output/"source_manifest.json",dict(design_sources=[str(p.relative_to(dut)) for p in staged],
            compile_command=command,reference_rtl_auto_added=False,tree_sha256=result["tree_sha256"]))
        compiled=run_command(command,output,args.compile_timeout);save_command(output,"compile",compiled)
        if compiled["timed_out"]:result.update(status="compile_timeout",error="compilation exceeded timeout")
        elif compiled["exit_code"]:result.update(status="compile_fail",error="see compile.log")
        else:
            deadline=time.monotonic()+args.timeout;combined=[]
            for program in programs:
                run=output/f"program-{program['case_id']:03d}";run.mkdir()
                (run/"program.hex").write_text("\n".join(f"{w:04x}" for w in program["words"])+"\n")
                (run/"program.asm").write_text(disassemble(program["words"]))
                (run/"trace.mem").write_text("\n".join(map(str,program["trace"]))+"\n")
                (run/"cycle_trace.mem").write_text("".join(
                    str(len(epoch))+"\n"+"\n".join(map(str,epoch))+"\n" for epoch in program["cycle_epochs"]))
                write_json(run/"program.json",program)
                (output/"wave.vcd").unlink(missing_ok=True)
                budget=deadline-time.monotonic()
                if budget<=0:result.update(status="simulation_timeout",error="program suite exceeded timeout");break
                command=[str(output/"obj_dir/mips16_sim"),f"+TRACE={run/'cycle_trace.mem'}",f"+COUNT={len(program['trace'])}",
                    f"+CASE={program['case_id']}",f"+RESET_AT={program['reset_at']}"]
                sim=run_command(command,run,budget);save_command(run,"sim",sim)
                combined.append(dict(program=program["name"],**sim))
                verdict=parse_simulation(sim["stdout"],program)
                result["checks_executed"]+=verdict["checks_executed"]
                result["pipeline_checks"]+=verdict["pipeline_checks"]
                result["pipeline_cycles"]+=verdict["pipeline_cycles"]
                result["program_results"].append(dict(program=program["name"],group=program["group"],case_id=program["case_id"],
                    output_dir=str(run),status=verdict["status"],checks=verdict["checks_executed"]))
                for name in ["wave.vcd","program.hex","program.asm","program.json","trace.mem","cycle_trace.mem"]:
                    if (run/name).is_file():shutil.copy2(run/name,output/name)
                result["diagnostic_excerpt"]=sim["stdout"][-6000:]
                if sim["timed_out"]:result.update(status="simulation_timeout",error="program suite exceeded timeout");break
                if sim["exit_code"]:result.update(status="simulation_runtime_fail",error="see sim.log");break
                if verdict["status"]!="pass":
                    result.update(status=verdict["status"],failures=verdict["failures"],first_failure=verdict["first_failure"]);break
                result["programs_completed"]+=1
            else:result.update(status="pass",completed_cases=result["expected_cases"])
            write_json(output/"sim_output.json",combined)
            (output/"sim.log").write_text("\n".join(p["program"]+"\n"+p["stdout"]+p["stderr"] for p in combined))
    except (OSError,ValueError) as exc:result.update(status="tool_error",error=str(exc))
    result["waveform"]=wave_info(output/"wave.vcd")
    result["artifacts"]={name:str(output/name) for name in ["result.json","trace_report.json","compile.log","sim.log",
        "source_manifest.json","programs.json","program.hex","program.asm","program.json","trace.mem","cycle_trace.mem","sim_output.json"]
        if name in {"result.json","trace_report.json"} or (output/name).is_file()}
    write_json(output/"trace_report.json",build_trace_report(result));write_json(output/"result.json",result)
    return result


def verify_system(generated_dir: str) -> tuple[bool, str]:
    """ZeroRepo reviewer protocol; publish current artifacts in its working cwd.

    The working directory must be outside the submitted RTL tree. Each attempt
    retains its own candidate snapshot and build, without reusing old waveforms.
    """
    root, work = Path(generated_dir).resolve(), Path.cwd().resolve()
    if not root.is_dir() or work == root or root in work.parents:
        return False, "MIPS16 verification error: use an existing RTL directory and a separate reviewer working directory."
    published = ("wave.vcd", "tb.sv", "result.json", "trace_report.json", "source_manifest.json", "programs.json",
                 "program.hex", "program.asm", "program.json", "trace.mem", "cycle_trace.mem", "compile.log", "sim.log", "compile_output.json", "sim_output.json")
    for name in published:
        (work / name).unlink(missing_ok=True)
    runs = work / "mips16_runs"
    runs.mkdir(exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="run-", dir=runs))
    result = verify(argparse.Namespace(source_dir=root, output_dir=output,
        seed=1, case=0, verilator=default_verilator(), jobs=1,
        compile_timeout=240, timeout=30))
    for name in published:
        if (output / name).is_file():
            shutil.copy2(output / name, work / name)
    result["waveform"] = wave_info(work / "wave.vcd")
    result["artifacts"] = {name: str(work / name) for name in published if (work / name).is_file()}
    write_json(work / "result.json", result)
    write_json(work / "trace_report.json", build_trace_report(result))
    passed = result["status"] == "pass"
    mismatches = len(result["failures"])
    if result["status"] in {"function_fail", "incomplete", "simulation_timeout", "simulation_runtime_fail"}:
        mismatches = max(1, mismatches)
    message = [f"MIPS16 status: {result['status']}",
               f"Mismatches: {mismatches} in {result['checks_executed']} samples",
               f"Cases: {len(result.get('completed_cases', []))}/{len(result.get('expected_cases', CASES))}",
               f"Programs: {result['programs_completed']}/{result['programs_expected']}",
               f"Artifacts: {work}", f"Candidate snapshot: {output / 'dut'}"]
    if result.get("first_failure"):
        failure = result["first_failure"]
        message.append(f"Hint: Output '{failure['signal']}' has {mismatches} mismatches. "
                       f"First mismatch occurred at time {failure['time_tick']}.")
        message.append("First failure: " + json.dumps(failure, ensure_ascii=False))
    if result.get("error"):
        message.append("Error: " + result["error"])
        log = output / ("compile.log" if result["status"].startswith("compile") else "sim.log")
        if log.is_file():
            message.append(log.read_text(errors="replace")[-6000:])
    return passed, "\n".join(message)

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_dir", type=Path, nargs="?")
    parser.add_argument("--output-dir", type=Path, help="New or empty directory; defaults to a preserved /tmp directory.")
    parser.add_argument("--suite", choices=["original","extended"], default="original",
                        help="Original repository programs by default; extended is the previous supplemental suite.")
    parser.add_argument("--case", type=int, default=0, help="0 runs all cases in the selected suite.")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--list-cases", action="store_true")
    parser.add_argument("--verilator", default=default_verilator())
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--compile-timeout", type=float, default=300)
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args(argv)
    if args.list_cases:
        print(json.dumps(CASES if args.suite=="original" else EXTENDED_CASES, indent=2)); return 0
    if args.case not in [0, *(CASES if args.suite=="original" else EXTENDED_CASES)]:
        parser.error("invalid case for the selected suite")
    if not args.source_dir or not args.source_dir.is_dir():
        parser.error("provide an existing directory containing complete generated RTL")
    if not 0 <= args.seed <= 0xffffffff:
        parser.error("--seed must be an unsigned 32-bit integer")
    if args.jobs <= 0 or any(not math.isfinite(t) or t <= 0 for t in [args.timeout, args.compile_timeout]):
        parser.error("job count and timeouts must be positive and finite")
    if args.output_dir:
        root, output = args.source_dir.resolve(), args.output_dir.resolve()
        if output == root or root in output.parents:
            parser.error("output directory must be outside the input RTL tree")
        if output.exists() and (not output.is_dir() or any(output.iterdir())):
            parser.error("output directory must be new or empty; previous runs are never overwritten")
    result = verify(args)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["status"] == "pass" else 2 if result["status"] in {"tool_error", "incomplete"} else 1

if __name__ == "__main__":
    raise SystemExit(main())
