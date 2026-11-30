"""Regression checks for the official MIPS16 task, without model calls.

RTL controls use an existing ChipVerilog checkout, never ship golden RTL with
the task, and skip when that optional checkout/toolchain is unavailable.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil

import pytest


ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "rtl_dataset/mips_16_core_top"
spec = importlib.util.spec_from_file_location("mips16_verifier", TASK / "verify_test/mips16_system_verify.py")
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)


def test_previous_isa_only_pass_cannot_satisfy_restored_verdict():
    program = verifier.generate(selected_case=1)[0]
    transitions = len(program["trace"]) - 1
    summary = dict(checks=4 + 2 * transitions, failures=0,
                   transitions_done=transitions, epochs=1, reset_checks=4,
                   cycles=transitions)
    stdout = (f"MIPS16_EPOCH_DONE 1 1 {transitions}\n"
              f"MIPS16_SUMMARY {json.dumps(summary)}\nMIPS16_TEST_PASS\n")
    assert verifier.parse_simulation(stdout, program)["status"] == "incomplete"


def test_pipeline_failure_keeps_boundary_and_full_width_evidence():
    failure = dict(time_tick=123, signal="ID_pipeline_reg_out", check_id="no_forwarding_operand1",
                   case_id=1, epoch=1, trace_index=3,
                   actual="0000004000000000", expected="0000008000000000",
                   mask="003fffc000000000")
    report = verifier.build_trace_report(dict(first_failure=failure, status="function_fail", waveform={}))
    first = report["first_divergence"]
    assert first["signal"] == "ID_pipeline_reg_out"
    assert first["mask"] == int(failure["mask"], 16)
    assert first["dut_path"].endswith("[63:0]")


@pytest.fixture(scope="module")
def official_checkout():
    root = Path(os.environ.get("CHIPVERILOG_ROOT", str(Path.home() / "ChipVerilog")))
    if not (root / "Src/mips_16/trunk/rtl/mips_16_core_top.v").is_file():
        pytest.skip("optional official ChipVerilog checkout not present")
    return root


def test_spec_describes_behavior_without_prescribing_internal_interfaces():
    text = (TASK / "mips16_system.md").read_text()
    assert "five-stage static pipeline" in text
    assert "forwarding" in text and "fourth subsequent rising" in text
    for forbidden in ["Source:", "SHA-256:", "description.txt",
                      "_stage_inst", "pipeline_reg_out", "57-bit", "```verilog"]:
        assert forbidden not in text
    assert not re.search(r"^\s*module\s+\w+", text, re.M)
    tb = (TASK / "verify_test/mips16_testbench.sv").read_text()
    assert "dut." not in tb


def test_immediate_dependency_requires_three_hold_clocks():
    words = [(9 << 12) | (1 << 9) | 7, (9 << 12) | (2 << 9) | (1 << 6) | 1] + [0] * 254
    assert verifier.pipeline_schedule(words, 3, {}) == [1, 2, 2, 2, 2, 3]


def test_all_program_schedules_preserve_isa_paths():
    for suite in ["original", "extended"]:
        for program in verifier.generate(suite=suite):
            epochs = verifier.cycle_epochs(program)
            assert all(epoch for epoch in epochs)


@pytest.fixture(scope="module")
def verilator():
    binary = verifier.default_verilator()
    if not shutil.which(binary):
        pytest.skip("Verilator not available")
    return binary


def evaluate(source, output, verilator, case=0):
    return verifier.verify(argparse.Namespace(
        source_dir=source, output_dir=output, seed=1, case=case, suite="original",
        verilator=verilator, jobs=2, compile_timeout=240, timeout=60,
    ))


def official_source(checkout, target):
    """Replace only the original TB's hierarchical ROM load with file loading.

    This adapts input initialization for the external-port-only TB; all pipeline
    and instruction implementation code is copied unchanged from the checkout.
    """
    shutil.copytree(checkout / "Src/mips_16/trunk/rtl", target)
    path = target / "instruction_mem.v"
    text, count = re.subn(r'(reg\s+\[15:0\]\s+rom\s*\[[^;]+;)',
                          r'\1\n    initial $readmemh("program.hex", rom);', path.read_text(), count=1)
    assert count == 1
    path.write_text(text)
    return target


@pytest.mark.parametrize("rename", [False, True])
def test_official_pipeline_passes_with_unrestricted_internal_names(official_checkout, verilator, tmp_path, rename):
    source = official_source(official_checkout, tmp_path / "official")
    if rename:
        # Rename modules, instances, arrays, buses and internal ports. Only the
        # public module and three public port names stay stable. A checker tied
        # to the official skeleton would fail to compile this equivalent source.
        texts = {p: p.read_text() for p in source.glob("*.v")}
        tokens = set(re.findall(r"\b[A-Za-z_]\w*\b", "\n".join(texts.values())))
        keywords = {"module", "endmodule", "input", "output", "wire", "reg", "always", "posedge", "negedge",
                    "if", "else", "begin", "end", "assign", "case", "endcase", "default", "initial",
                    "or", "include", "define", "ifndef", "ifdef", "endif", "readmemh", "display",
                    "stop", "timescale", "clk", "rst", "pc", "mips_16_core_top", "b0", "b1", "bx",
                    "d0", "d1", "x", "ns", "ps"}
        # Only identifier tokens present in the original design are renamed;
        # file names, compiler directives and Verilog literals remain intact.
        identifiers = {name for name in tokens if ("_" in name or name in {"rom", "ram", "a", "b", "r", "cmd", "instruction", "imem", "dmem"})
                       and name not in keywords and not name.startswith(("OP_", "ALU_", "BRANCH_", "USE_", "CODE_", "PC_", "INSTR_", "DATA_"))}
        for path, text in texts.items():
            text = re.sub(r"\b[A-Za-z_]\w*\b", lambda m: "private_" + m[0] if m[0] in identifiers else m[0], text)
            # The include filename is a filesystem input, not an RTL identifier.
            text = text.replace('"private_mips_16_defs.v"', '"mips_16_defs.v"')
            path.write_text(text)
    result = evaluate(source, tmp_path / "positive", verilator)
    assert result["status"] == "pass", result
    assert result["programs_completed"] == result["programs_expected"] == 4
    assert result["pipeline_checks"] == result["pipeline_cycles"] > 0
    assert not result["reference_rtl_auto_added"]


@pytest.mark.parametrize("mutation", ["disable_hazards", "omit_bubble"])
def test_pipeline_mutations_are_rejected(official_checkout, verilator, tmp_path, mutation):
    source = official_source(official_checkout, tmp_path / "mutant")
    if mutation == "disable_hazards":
        path = source / "hazard_detection_unit.v"
        text = path.read_text()
        changed = text.replace("pipeline_stall_n = 0;", "pipeline_stall_n = 1;")
    else:
        path = source / "ID_stage.v"
        text = path.read_text()
        changed = text.replace("( instruction_decode_en )?  ir_dest : 0", "ir_dest")
    assert changed != text, "official control source changed; update the targeted mutation"
    path.write_text(changed)
    result = evaluate(source, tmp_path / "negative", verilator, case=1)
    assert result["status"] == "function_fail", result
    assert result["first_failure"]["check_id"] == "pipeline_pc"
