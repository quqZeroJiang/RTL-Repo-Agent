"""Portable defaults for the bundled benchmark and optional HDL toolchain."""
from __future__ import annotations

import os
from pathlib import Path
import shutil

REPO_ROOT = Path(__file__).resolve().parents[2]


def realbench_root() -> Path:
    """Prefer an explicit override, bundled data, then the legacy checkout."""
    override = os.environ.get("ZEROREPO_REALBENCH_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    candidates = (REPO_ROOT / "RealBench", REPO_ROOT.parent / "RealBench", Path.home() / "RealBench")
    return next((root for root in candidates if (root / "benchmark_info.py").is_file()), candidates[0])


def verilator_bin(configured: str = "") -> str:
    """Explicit configuration wins over PATH and legacy per-user installs."""
    configured = configured or os.environ.get("ZEROREPO_RTL_DEBUG_TOOLCHAIN_BIN", "")
    if configured:
        return str(Path(configured).expanduser().resolve())
    found = shutil.which("verilator")
    if found:
        return str(Path(found).parent)
    for directory in (Path.home() / "miniconda3/envs/realbench/bin", Path.home() / "miniconda3/bin"):
        if (directory / "verilator").is_file():
            return str(directory)
    return ""
