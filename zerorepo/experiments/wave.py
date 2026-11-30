"""Read-only waveform queries shared by CLI agents and ZeroRepo debug tools."""
from pathlib import Path

from .common import read_json


def query(directory: Path, mode: str, signals: list[str], time_range=None, pattern="", limit=100) -> dict:
    from zerorepo.rtl_impl.debug_agent.trace_report import (
        VCDVCD, list_vcd_signals_query, sample_vcd_signals, build_first_divergence_report,
    )
    if not (directory / "wave.vcd").is_file() or VCDVCD is None:
        return {"status": "missing_vcd", "message": "No waveform or vcdvcd dependency unavailable"}
    vcd = VCDVCD(str(directory / "wave.vcd"), store_tvs=True)
    if mode == "signals":
        result = list_vcd_signals_query(vcd, pattern=pattern, limit=limit)
    elif mode == "probe":
        if time_range is None or time_range[0] < 0 or time_range[0] > time_range[1]:
            raise ValueError("probe requires --time-range START END in VCD ticks")
        result = sample_vcd_signals(vcd, signals, time_range=tuple(time_range), mode="changes", max_rows=limit)
    else:
        if not (directory / "rtl.sv").is_file():
            return {"status": "missing_rtl", "message": "Candidate rtl.sv is needed for divergence analysis"}
        sim = directory / "sim_output.json"
        result = build_first_divergence_report(rtl_path=directory / "rtl.sv", output_dir=directory, vcd=vcd,
            sim_log_json=sim.read_text() if sim.is_file() else None, signals=signals or None,
            time_window=tuple(time_range) if time_range else None,
            runtime_top_module=read_json(directory / "result.json", {}).get("top_module"))
    result["vcd_timescale"] = getattr(vcd, "timescale", None)
    result["time_unit"] = "VCD ticks"
    return result
